import os
import subprocess
import sys
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
FIX = os.path.join(ROOT, "tests", "fixtures")
BUS = os.path.join(FIX, "bus.jpg")
CLIP = os.path.join(FIX, "people_clip.mp4")
PI_SCRIPT = os.path.join(ROOT, "pi", "pi_stream_server.py")


def free_port():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


@pytest.fixture(scope="session")
def detector():
    """REAL YOLO11n model (no mocks)."""
    from aurora import paths
    from aurora.detector import Detector
    if not os.path.isfile(paths.MODEL_PATH):
        pytest.skip("models/yolo11n.pt missing")
    d = Detector()
    d.start_loading()
    d.ensure_pose()                    # the gun-threat tests must exercise the real pose model
    t0 = time.time()
    while (d.state not in ("ready", "error") or d.pose_state not in ("ready", "error")) \
            and time.time() - t0 < 120:
        time.sleep(0.2)
    assert d.state == "ready", d.message
    assert d.pose_state == "ready", d.pose_message
    return d


@pytest.fixture
def cfg(tmp_path):
    from aurora import config
    c = config.load(str(tmp_path / "none.json"))
    # Keep the working tree clean: engine tests run against real frames and
    # disconnect scenarios, so evidence recording is off for the shared fixture.
    # Capture itself (photo + clip + sidecar + categories) has its own tests.
    c["record_evidence"] = False
    c["evidence"]["save_human"] = False
    return c


@pytest.fixture
def engine(detector, cfg, tmp_path):
    from aurora.engine import Engine
    e = Engine(cfg, detector, str(tmp_path / "config.json"))
    yield e
    e.shutdown()


class FakePi:
    """TEST FIXTURE: the project's own pi_stream_server.py serving a still JPEG (not a camera)."""

    def __init__(self, port=None):
        self.port = port or free_port()
        self.proc = None

    def start(self):
        self.proc = subprocess.Popen([sys.executable, PI_SCRIPT, "--port", str(self.port), "--test-image", BUS,
                                      "--fps", "10"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        import socket
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", self.port), 0.2).close()
                return self
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("fake pi did not start")

    def stop(self):
        if self.proc:
            self.proc.kill()
            self.proc.wait()
            self.proc = None

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}/video_feed"


@pytest.fixture
def fakepi():
    p = FakePi().start()
    yield p
    p.stop()


def wait_for(fn, timeout=30, step=0.1):
    t0 = time.time()
    while time.time() - t0 < timeout:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return False
