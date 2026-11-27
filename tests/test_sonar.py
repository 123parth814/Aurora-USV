"""Sonar manager: bands, validation, live polling, staleness, reconnect, demo."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from aurora import config
from aurora.sonar import SonarManager, validate_settings, zone_for
from conftest import free_port, wait_for

TH = {"critical_cm": 50.0, "warn_cm": 100.0, "caution_cm": 200.0}


@pytest.mark.parametrize("cm,expected", [
    (320, "NORMAL"), (200, "CAUTION"), (150, "CAUTION"), (100, "CAUTION"),
    (99.9, "WARNING"), (50, "WARNING"), (49.9, "CRITICAL"), (0, "CRITICAL"),
    (None, "UNKNOWN"),
])
def test_zone_bands(cm, expected):
    assert zone_for(cm, TH) == expected


def test_validate_settings_rejects_inverted_bands_and_bad_mode():
    base = dict(config.load("/nonexistent/config.json")["sonar"])
    with pytest.raises(ValueError):
        validate_settings(base, {"critical_cm": 150})        # crit > warn
    with pytest.raises(ValueError):
        validate_settings(base, {"mode": "turbo"})
    with pytest.raises(ValueError):
        validate_settings(base, {"poll_ms": 10})
    with pytest.raises(ValueError):
        validate_settings(base, {"host": "not a host"})
    with pytest.raises(ValueError):
        validate_settings(base, {"port": 99999})
    out = validate_settings(base, {"host": "http://192.168.43.51/distance", "port": "80",
                                   "critical_cm": 40, "warn_cm": 90, "caution_cm": 180})
    assert out["host"] == "192.168.43.51" and out["port"] == 80
    assert out["critical_cm"] == 40 and out["warn_cm"] == 90 and out["caution_cm"] == 180


class SonarHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        srv = self.server
        srv.hits += 1
        if self.path.split("?")[0] != "/distance":
            self.send_error(404)
            return
        body = json.dumps(srv.payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class FakeSonar:
    def __init__(self, port=None):
        self.port = port or free_port()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", self.port), SonarHandler)
        self.httpd.payload = {"device": "AURORA_SONAR", "distance_cm": 125.4,
                              "status": "ACTIVE", "timestamp": "2026-10-30T10:00:00"}
        self.httpd.hits = 0
        self.thread = None

    def start(self):
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        return self

    def set(self, **kw):
        self.httpd.payload = dict(self.httpd.payload, **kw)

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def make_cfg(port, poll=120, timeout=1.0):
    cfg = config.load("/nonexistent/config.json")
    cfg["sonar"].update({"enabled": True, "mode": "live", "host": "127.0.0.1", "port": port,
                         "poll_ms": poll, "timeout_s": timeout})
    return cfg


def manager(cfg, events=None):
    events = events if events is not None else []
    m = SonarManager(cfg, on_event=lambda kind, sev, msg, **kw: events.append((kind, sev, msg)))
    return m, events


def test_live_polling_history_and_band_events():
    fake = FakeSonar().start()
    try:
        cfg = make_cfg(fake.port)
        m, events = manager(cfg)
        m.start()
        assert wait_for(lambda: m.status()["samples"] >= 2, 6), m.status()
        st = m.status()
        assert st["status"] == "ONLINE"
        assert st["distance_cm"] == 125.4 and st["zone"] == "CAUTION"
        assert st["simulated"] is False and st["live"] is True and st["stale"] is False
        assert len(st["history"]) >= 2
        assert st["thresholds"] == {"caution_cm": 200.0, "warn_cm": 100.0, "critical_cm": 50.0}

        fake.set(distance_cm=42.0)
        assert wait_for(lambda: m.status()["zone"] == "CRITICAL", 6), m.status()
        assert any(sev == "critical" and "SONAR CRITICAL" in msg for _k, sev, msg in events)
        # the close reading is what the dashboard shows, not a fabricated one
        assert m.status()["distance_cm"] == 42.0
        m.stop()
    finally:
        fake.stop()


def test_invalid_and_out_of_range_readings_are_not_live_values():
    fake = FakeSonar().start()
    try:
        fake.set(status="INVALID", distance_cm=None)
        m, _ = manager(make_cfg(fake.port))
        m.start()
        assert wait_for(lambda: m.status()["status"] == "OFFLINE", 6), m.status()
        st = m.status()
        assert st["distance_cm"] is None and st["live"] is False and st["stale"] is True
        assert "INVALID" in st["error"]
        fake.set(status="ACTIVE", distance_cm=9999)          # outside HC-SR04 range
        assert wait_for(lambda: "outside" in m.status()["error"], 6), m.status()
        assert m.status()["distance_cm"] is None
        m.stop()
    finally:
        fake.stop()


def test_non_json_reply_is_reported_not_guessed():
    class TextHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"<html>not a sensor</html>"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    port = free_port()
    httpd = ThreadingHTTPServer(("127.0.0.1", port), TextHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        m, _ = manager(make_cfg(port))
        m.start()
        assert wait_for(lambda: "JSON" in m.status()["error"], 6), m.status()
        assert m.status()["status"] == "OFFLINE"
        m.stop()
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_reconnects_after_device_comes_back():
    port = free_port()
    m, events = manager(make_cfg(port))
    m.start()
    assert wait_for(lambda: m.status()["status"] == "OFFLINE", 6), m.status()
    assert any(kind == "error" for kind, _s, _m in events)
    fake = FakeSonar(port).start()
    try:
        assert wait_for(lambda: m.status()["status"] == "ONLINE", 12), m.status()
        assert m.status()["reconnects"] >= 1
        assert any(kind == "connect" for kind, _s, _m in events)
    finally:
        m.stop()
        fake.stop()


def test_device_loss_keeps_last_reading_but_marks_it_stale():
    fake = FakeSonar().start()
    m, _ = manager(make_cfg(fake.port))
    m.start()
    assert wait_for(lambda: m.status()["status"] == "ONLINE", 6)
    assert m.status()["distance_cm"] == 125.4
    fake.stop()
    assert wait_for(lambda: m.status()["status"] == "OFFLINE", 8), m.status()
    st = m.status()
    assert st["distance_cm"] == 125.4, "the last successful reading must stay visible"
    assert st["stale"] is True and st["live"] is False
    assert st["last_ok"] and st["last_ok_age_s"] > 0
    m.stop()


def test_demo_mode_is_labelled_simulated_and_never_mixed():
    cfg = config.load("/nonexistent/config.json")
    cfg["demo_mode"] = True
    cfg["sonar"].update({"host": "", "poll_ms": 100})
    m, _ = manager(cfg)
    m.start()
    assert wait_for(lambda: m.status()["status"] == "ONLINE", 5), m.status()
    st = m.status()
    assert st["mode"] == "demo" and st["simulated"] is True
    assert st["live"] is False, "simulated readings must never present as live"
    assert 0 < st["distance_cm"] <= 400
    cfg["demo_mode"] = False
    cfg["sonar"].update({"mode": "off"})
    assert wait_for(lambda: m.status()["status"] == "DISABLED", 4)
    assert m.status()["stale"] is True, "a stopped feed may not look live"
    m.stop()
