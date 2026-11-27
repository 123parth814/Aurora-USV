import io
import json
import os

import pytest

from aurora import paths
from aurora.db import EventStore
from aurora.server import create_app
from conftest import CLIP, free_port, wait_for


@pytest.fixture
def client(engine):
    app = create_app(engine)
    return app.test_client(), engine


def test_dashboard_and_status(client):
    c, e = client
    r = c.get("/")
    # / is the animated landing page; /dashboard is the console
    assert r.status_code == 200 and b"AURORA" in r.data and b"ENTER CONSOLE" in r.data
    assert b"TRINETRA FOUNDATION" in r.data
    d = c.get("/dashboard")
    assert d.status_code == 200 and b"AUTONOMOUS SURVEILLANCE" in d.data and b"app.js" in d.data
    assert b"Event timeline" in d.data and b"sonChart" in d.data
    for f in ("style.css", "app.js", "sounds.js", "landing.html",
              "devices.html", "network.html", "evidence.html", "manage.js", "evidence.js"):
        assert c.get("/static/" + f).status_code == 200
    s = c.get("/api/status").get_json()
    assert s["app"] == "AURORA" and s["model"]["state"] == "ready" and s["mode"] == "NO SOURCE"
    assert s["brand"]["organisation"] == "TRINETRA FOUNDATION"
    assert s["camera"]["configured"] is False
    assert s["sonar"]["device"] == "AURORA_SONAR"
    assert s["firearm"]["enabled"] is False
    assert s["devices_online"] >= 1          # the AI engine is loaded


def test_rotate_and_gun_settings(client):
    c, _ = client
    r = c.post("/api/rotate", json={})
    assert r.get_json()["ok"] and r.get_json()["rotation"] == 90
    r = c.post("/api/rotate", json={})
    assert r.get_json()["rotation"] == 180
    s = c.post("/api/settings", json={"gun_detect": True}).get_json()["status"]
    assert s["gun_detect"] is True and s["threat"]["level"] == "none"


def test_start_without_source_is_clean_error(client):
    c, _ = client
    r = c.post("/api/start")
    assert r.status_code == 400 and not r.get_json()["ok"]


def test_stream_source_validation_and_settings(client):
    c, _ = client
    assert c.post("/api/source", json={"type": "stream", "value": ""}).status_code == 400
    assert c.post("/api/source", json={"type": "bogus"}).status_code == 400
    s = c.post("/api/settings", json={"confidence": 0.5}).get_json()["status"]
    assert s["confidence"] == 0.5


def test_upload_rejects_non_video(client):
    c, _ = client
    r = c.post("/api/upload", data={"file": (io.BytesIO(b"hello"), "notes.txt")}, content_type="multipart/form-data")
    assert r.status_code == 400


def test_upload_video_plays_with_detection(client, monkeypatch, tmp_path):
    c, e = client
    monkeypatch.setattr(paths, "VIDEOS_DIR", str(tmp_path / "videos"))
    data = open(CLIP, "rb").read()
    r = c.post("/api/upload", data={"file": (io.BytesIO(data), "demo.mp4")}, content_type="multipart/form-data")
    assert r.get_json()["ok"]
    assert wait_for(lambda: c.get("/api/status").get_json()["persons"] >= 3, 40)
    assert c.get("/api/status").get_json()["mode"] == "PLAYBACK / DEMO"
    assert any(v["name"] == "demo.mp4" for v in c.get("/api/videos").get_json())


def test_video_feed_streams_jpeg(client):
    c, e = client
    r = c.get("/video_feed", buffered=False)
    chunk = next(iter(r.response))
    assert b"image/jpeg" in chunk
    r.close()


def test_device_pages_and_configuration_endpoints(client):
    c, e = client
    for path, marker in (("/devices", b"DEVICE &amp; SYSTEM CONFIGURATION"),
                         ("/network", b"NETWORK DIAGNOSTICS"),
                         ("/evidence-browser", b"EVIDENCE ARCHIVE")):
        r = c.get(path)
        assert r.status_code == 200 and marker in r.data, path

    r = c.post("/api/camera/config", json={"host": "http://192.168.43.50:81/stream",
                                           "port": 81, "stream_path": "stream"})
    cam = r.get_json()["camera"]
    assert cam["host"] == "192.168.43.50" and cam["stream_url"] == "http://192.168.43.50:81/stream"
    assert cam["stream_path"] == "/stream"
    assert c.post("/api/camera/config", json={"port": 99999}).status_code == 400
    assert c.post("/api/camera/config", json={"host": "bad host"}).status_code == 400

    # no SonarManager attached in this fixture: the API must say so, not invent data
    son = c.get("/api/sonar").get_json()
    assert son["status"] == "DISABLED" and son["distance_cm"] is None
    assert c.post("/api/sonar/config", json={"critical_cm": 10}).status_code == 400

    dead = c.post("/api/devices/test", json={"target": "camera", "host": "127.0.0.1",
                                              "port": free_port()}).get_json()
    assert dead["ok"] and dead["result"]["reachable"] is False and dead["result"]["error"]

    assert c.post("/api/demo", json={"enabled": True}).get_json()["demo_mode"] is True
    assert c.get("/api/status").get_json()["demo_mode"] is True
    assert c.post("/api/demo", json={"enabled": False}).get_json()["demo_mode"] is False

    assert c.get("/api/firearm").get_json()["state"] in ("idle", "unavailable")
    ack = c.post("/api/alert/ack", json={}).get_json()
    assert ack["ok"] and ack["alert"]["acknowledged"] is False


def test_timeline_evidence_and_traversal(client, tmp_path):
    c, e = client
    store = EventStore(str(tmp_path / "events.db"))
    e.store = store
    try:
        e.event("detect", "HUMAN DETECTED - 1 visible", source="CAM", confidence=0.9)
        e.event("gun", "POSSIBLE WEAPON AIMED AT THE CAMERA", source="AI")
        data = c.get("/api/timeline?limit=10").get_json()
        assert data["store"] is True and len(data["events"]) == 2
        assert data["events"][0]["severity"] == "detection"
        assert data["events"][0]["description"].startswith("POSSIBLE")
        assert c.get("/api/timeline?severity=critical").get_json()["events"] == []
        assert c.get("/api/timeline?severity=nonsense").status_code == 400
        summary = c.get("/api/evidence/summary").get_json()
        assert summary["db_available"] is True and "by_category" in summary
        assert isinstance(c.get("/api/evidence").get_json(), list)
        r = c.get("/evidence/..%2Fconfig.json")
        assert r.status_code == 404, "evidence route must not escape the evidence folder"
    finally:
        e.store = None
        store.close()


def test_stop_start_reconnect_endpoints_and_shutdown(client):
    c, e = client
    e.set_source("file", CLIP, persist=False)
    assert c.post("/api/stop").get_json()["ok"]
    assert not c.get("/api/status").get_json()["running"]
    assert c.post("/api/start").get_json()["ok"]
    assert c.post("/api/reconnect").get_json()["ok"]
    assert wait_for(lambda: c.get("/api/status").get_json()["source"]["state"] == "connected", 20)
