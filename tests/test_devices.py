"""Device addressing, HTTP probing, diagnostics and discovery."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from aurora import config, devices
from conftest import free_port, wait_for


class DeviceHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        payload = getattr(self.server, "payload", None)
        if payload is None or self.path.split("?")[0] not in self.server.paths:
            self.send_error(404)
            return
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def fake_device(payload, paths=("/health", "/distance", "/stream")):
    port = free_port()
    httpd = ThreadingHTTPServer(("127.0.0.1", port), DeviceHandler)
    httpd.payload = payload
    httpd.paths = paths
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return port, httpd


def test_build_url_and_device_urls():
    assert devices.build_url("192.168.43.50", 81, "/stream") == "http://192.168.43.50:81/stream"
    assert devices.build_url("http://192.168.43.50", 81, "health") == "http://192.168.43.50:81/health"
    assert devices.build_url("aurora-cam.local", 81, "/stream") == "http://aurora-cam.local:81/stream"
    cfg = config.load("/nonexistent/config.json")
    cfg["camera"].update({"host": "192.168.43.50", "port": 81})
    cfg["sonar"].update({"host": "aurora-sonar.local", "port": 80})
    assert devices.camera_stream_url(cfg) == "http://192.168.43.50:81/stream"
    assert devices.camera_health_url(cfg) == "http://192.168.43.50:81/health"
    assert devices.sonar_url(cfg) == "http://aurora-sonar.local:80/health"
    assert devices.sonar_url(cfg, "distance") == "http://aurora-sonar.local:80/distance"
    with pytest.raises(ValueError):
        devices.build_url("", 80, "/health")


def test_probe_and_classify_camera():
    port, httpd = fake_device({"device": "AURORA_CAM", "status": "ACTIVE", "ip": "127.0.0.1",
                               "resolution": "VGA 640x480", "fps": 11.8})
    try:
        res = devices.probe("127.0.0.1", port, "/health", timeout=2, device="camera")
        assert res["reachable"] and res["status"] == 200
        assert res["latency_ms"] is not None and res["latency_ms"] >= 0
        assert res["ip"] == "127.0.0.1"
        classified = devices.classify_probe(res, "camera")
        assert classified["recognised"] and classified["device_status"] == "ACTIVE"
        assert classified["device_resolution"] == "VGA 640x480"
        assert classified["summary"].startswith("AURORA_CAM online")
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_probe_reports_wrong_identifier_and_dead_port():
    port, httpd = fake_device({"device": "SOMETHING_ELSE", "status": "ACTIVE"})
    try:
        res = devices.classify_probe(devices.probe("127.0.0.1", port, "/health", 2, "sonar"), "sonar")
        assert res["reachable"] and not res["recognised"]
        assert "did not identify" in res["summary"]
    finally:
        httpd.shutdown()
        httpd.server_close()

    dead = devices.probe("127.0.0.1", free_port(), "/health", timeout=0.5, device="sonar")
    assert dead["reachable"] is False and dead["error"]
    assert dead["latency_ms"] is None


def test_diagnostics_checks_both_devices_in_parallel():
    port, httpd = fake_device({"device": "AURORA_CAM", "status": "ACTIVE"})
    try:
        cfg = config.load("/nonexistent/config.json")
        cfg["camera"].update({"host": "127.0.0.1", "port": port})
        cfg["sonar"].update({"host": "127.0.0.1", "port": free_port()})
        diag = devices.diagnostics(cfg, timeout=1)
        assert diag["camera"]["recognised"] is True
        assert diag["sonar"]["reachable"] is False and diag["sonar"]["summary"]
        assert isinstance(diag["local_addresses"], list)
        assert diag["notes"] and "isolation" in " ".join(diag["notes"]).lower()
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_discover_reports_only_identified_devices():
    port, httpd = fake_device({"device": "AURORA_CAM", "status": "ACTIVE"})
    try:
        cfg = config.load("/nonexistent/config.json")
        cfg["camera"].update({"host": "127.0.0.1", "port": port})
        found = devices.discover(cfg, timeout=0.6, scan_subnet=False)
        assert len(found) == 1
        assert found[0]["device"] == "camera" and found[0]["name"] == "AURORA_CAM"
        assert found[0]["configured"] is True and found[0]["ip"] == "127.0.0.1"

        cfg["camera"].update({"host": "", "port": port})
        assert devices.discover(cfg, timeout=0.4, scan_subnet=False) == []
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_resolve_reports_unknown_hosts():
    ok = devices.resolve("127.0.0.1")
    assert ok["ok"] and ok["ip"] == "127.0.0.1"
    bad = devices.resolve("aurora-does-not-exist.invalid")
    assert not bad["ok"] and "resolve" in bad["error"]
    assert devices.resolve("")["ok"] is False
