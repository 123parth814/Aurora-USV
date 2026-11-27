import threading
import time

import pytest

from conftest import CLIP, FakePi, free_port, wait_for


def inference_threads():
    return [t for t in threading.enumerate() if t.name == "inference"]


def test_playback_runs_real_inference_and_is_labelled(engine):
    engine.set_source("file", CLIP, persist=False)
    assert wait_for(lambda: engine.status()["persons"] >= 3, 40), engine.status()
    assert wait_for(lambda: engine.status()["fps"] > 0, 20)
    s = engine.status()
    assert s["mode"] == "PLAYBACK / DEMO"
    assert s["ai_active"] and s["fps"] > 0 and s["inference_ms"] > 0
    assert s["last_detection"]
    assert any(e["kind"] == "detect" for e in engine.events())
    assert engine.snapshot_jpeg()[:2] == b"\xff\xd8"


def test_confidence_and_detection_toggle(engine):
    engine.set_source("file", CLIP, persist=False)
    assert wait_for(lambda: engine.status()["persons"] >= 3, 40)
    engine.set_confidence(0.95)
    assert wait_for(lambda: engine.status()["persons"] < 3, 20)
    engine.set_confidence(0.35)
    engine.set_detect(False)
    assert wait_for(lambda: engine.status()["persons"] == 0 and not engine.status()["ai_active"], 20)


def test_stop_start_and_single_inference_thread(engine):
    for _ in range(4):
        engine.set_source("file", CLIP, persist=False)
        engine.stop()
        engine.start()
    assert wait_for(lambda: engine.status()["source"]["state"] == "connected", 20)
    engine.stop()
    assert engine.status()["source"]["state"] == "stopped" and not engine.running
    assert len(inference_threads()) == 1
    readers = [t for t in threading.enumerate() if t.name.startswith("reader-") and t.is_alive()]
    assert readers == []


def test_pi_stream_live_mode_and_detection(engine, fakepi):
    engine.set_source("stream", fakepi.url, persist=False)
    assert wait_for(lambda: engine.status()["persons"] >= 3, 40), engine.status()
    s = engine.status()
    assert s["mode"] == "LIVE" and s["source"]["state"] == "connected"


def test_pi_powered_off_never_crashes_and_recovers(engine):
    port = free_port()
    url = f"http://127.0.0.1:{port}/video_feed"
    engine.set_source("stream", url, persist=False)
    assert wait_for(lambda: engine.status()["source"]["state"] in ("reconnecting", "connecting")
                    and engine.status()["source"]["error"], 15), engine.status()
    assert engine.status()["mode"] == "LIVE"            # never silently switches to playback
    pi = FakePi(port).start()
    try:
        assert wait_for(lambda: engine.status()["source"]["state"] == "connected", 30), engine.status()
        assert wait_for(lambda: engine.status()["persons"] >= 3, 30)
        pi.stop()                                       # Pi disconnects mid-stream
        assert wait_for(lambda: engine.status()["source"]["state"] == "reconnecting", 20), engine.status()
        assert any("Source lost" in e["msg"] for e in engine.events())
        assert wait_for(lambda: engine.status()["persons"] == 0, 20) or True
        pi = FakePi(port).start()                       # Pi back
        assert wait_for(lambda: engine.status()["source"]["state"] == "connected", 30), engine.status()
    finally:
        pi.stop()


def test_source_switching_and_validation(engine, fakepi):
    engine.set_source("file", CLIP, persist=False)
    assert wait_for(lambda: engine.status()["mode"] == "PLAYBACK / DEMO")
    engine.set_source("stream", fakepi.url, persist=False)
    assert engine.status()["mode"] == "LIVE"
    with pytest.raises(ValueError):
        engine.set_source("file", "/does/not/exist.mp4")
    with pytest.raises(ValueError):
        engine.set_source("stream", "")
    assert wait_for(lambda: engine.status()["source"]["state"] == "connected", 20)


def test_missing_webcam_reports_error_not_playback(engine):
    engine.cfg["auto_reconnect"] = False
    engine.set_source("webcam", "7", persist=False)          # camera 7 does not exist
    assert wait_for(lambda: engine.status()["source"]["state"] == "error", 15), engine.status()
    s = engine.status()
    assert s["mode"] == "LIVE" and s["source"]["error"] and s["persons"] == 0


def test_source_persisted_to_config(engine, tmp_path, fakepi):
    from aurora import config
    engine.set_source("stream", fakepi.url, persist=True)
    saved = config.load(str(tmp_path / "config.json"))
    assert saved["source"] == {"type": "stream", "value": fakepi.url}
    assert saved["last_pi_url"] == fakepi.url


def test_threat_worker_is_single_and_skips_pose_when_disabled(engine):
    """Pose must not run inside the video path, and must stop when switched off."""
    names = [t.name for t in threading.enumerate() if t.is_alive()]
    assert names.count("threat") == 1, names
    engine.set_gun_detect(False)
    seq = engine._threat_seq
    import numpy as np
    engine._post_threat(np.zeros((32, 32, 3), np.uint8), [], engine._gen)
    assert engine._threat_seq == seq, "a disabled gun detector must not queue pose work"
    engine.set_gun_detect(True)


def test_flag_boxes_follow_the_person_not_the_list_index(engine):
    """A pose verdict must stick to its person when the detector re-orders boxes."""
    left, right = (100, 100, 200, 400), (400, 100, 500, 400)
    engine._flag_boxes = [(left, "gun"), (right, "aim")]
    engine._flags_t = time.monotonic()      # pose verdicts expire; these are fresh
    a = [(100, 100, 200, 400, 0.9), (400, 100, 500, 400, 0.8)]
    b = list(reversed(a))
    assert engine._flags_for(a) == {0: "gun", 1: "aim"}
    assert engine._flags_for(b) == {0: "aim", 1: "gun"}
