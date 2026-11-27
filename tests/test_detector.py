import cv2
from conftest import BUS, FIX


def test_real_model_detects_people_in_bus_photo(detector):
    img = cv2.imread(BUS)
    dets = detector.detect(img, 0.35)
    assert len(dets) >= 3
    assert all(0.35 <= d[4] <= 1.0 for d in dets)
    assert all(d[2] > d[0] and d[3] > d[1] for d in dets)


def test_confidence_threshold_filters(detector):
    img = cv2.imread(BUS)
    lo, hi = detector.detect(img, 0.1), detector.detect(img, 0.9)
    assert len(hi) <= len(lo)


def test_blank_frame_has_no_people(detector):
    import numpy as np
    assert detector.detect(np.zeros((480, 640, 3), np.uint8), 0.35) == []


def test_download_gives_up_after_bounded_attempts(tmp_path, monkeypatch):
    import pytest
    from aurora import detector as d
    monkeypatch.setattr(d.time, "sleep", lambda s: None)
    with pytest.raises(RuntimeError, match="3 attempts"):
        d.download_model(str(tmp_path / "m.pt"), url="http://127.0.0.1:1/none.pt")


def test_pose_on_person_crops_returns_frame_coordinates(detector):
    """Crop pose must map keypoints back into the frame, not the crop."""
    import numpy as np
    import pytest
    img = cv2.imread(BUS)
    h, w = img.shape[:2]
    full = detector.pose_detect(img, 0.3)
    if not full:
        pytest.skip("pose model found nobody in the fixture")
    people = detector.pose_detect(img, 0.3, boxes=[p[:4] for p in full])
    assert people, "crop pose found nobody"
    for (x1, y1, x2, y2, _c, kps, _kc) in people:
        assert kps is not None
        assert -2 <= x1 and x2 <= w + 2 and -2 <= y1 and y2 <= h + 2
        assert np.all(kps[:, 0] > -5) and np.all(kps[:, 0] < w + 5)
        assert np.all(kps[:, 1] > -5) and np.all(kps[:, 1] < h + 5)
    deltas = []
    for f in full:
        kps = f[5]
        if kps is None:
            continue
        deltas.append(min(np.hypot(g[5][0][0] - kps[0][0], g[5][0][1] - kps[0][1])
                          for g in people if g[5] is not None))
    assert deltas and min(deltas) < 0.08 * max(f[3] - f[1] for f in full)
