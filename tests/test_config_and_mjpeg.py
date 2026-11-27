import json
import time

import pytest

from aurora import config
from aurora.mjpeg import MjpegError, MjpegReader
from conftest import FakePi, free_port


@pytest.mark.parametrize("raw,expected", [
    ("192.168.1.50", "http://192.168.1.50:8000/video_feed"),
    ("192.168.1.50:8000", "http://192.168.1.50:8000/video_feed"),
    ("http://192.168.1.50:8000/video_feed", "http://192.168.1.50:8000/video_feed"),
    ("  pi.local  ", "http://pi.local:8000/video_feed"),
    ("http://10.0.0.2:9000/stream.mjpg", "http://10.0.0.2:9000/stream.mjpg"),
])
def test_normalize(raw, expected):
    assert config.normalize_stream_url(raw) == expected


@pytest.mark.parametrize("bad", ["", "   ", "ftp://x/y"])
def test_normalize_rejects(bad):
    with pytest.raises(ValueError):
        config.normalize_stream_url(bad)


def test_config_roundtrip_and_corrupt(tmp_path):
    p = str(tmp_path / "c.json")
    c = config.load(p)
    assert c["source"]["type"] == "auto" and c["confidence"] == 0.35
    c["source"] = {"type": "stream", "value": "http://x:1/y"}
    c["confidence"] = 0.6
    config.save(c, p)
    c2 = config.load(p)
    assert c2["source"]["value"] == "http://x:1/y" and c2["confidence"] == 0.6
    open(p, "w").write("{not json")
    c3 = config.load(p)                    # corrupt file must not crash
    assert c3["source"]["type"] == "auto"


def test_mjpeg_reads_frames_from_pi_server():
    pi = FakePi().start()
    try:
        r = MjpegReader(pi.url, timeout=3)
        r.open()
        f = r.read_frame()
        assert f.shape[0] > 100 and f.shape[2] == 3
        r.close()
    finally:
        pi.stop()


def test_mjpeg_unreachable_fails_fast():
    t0 = time.time()
    with pytest.raises(MjpegError):
        MjpegReader(f"http://127.0.0.1:{free_port()}/video_feed", timeout=2).open()
    assert time.time() - t0 < 5
