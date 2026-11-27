"""Evidence is filed by category with the right prefix, photo, clip and sidecar."""
import json
import os
import time

import cv2
import numpy as np

from aurora.evidence import EvidenceRecorder


def _jpeg(tint):
    f = np.full((160, 220, 3), tint, np.uint8)
    cv2.rectangle(f, (10, 10), (80, 80), (200, 40, 40), -1)
    ok, buf = cv2.imencode(".jpg", f, [cv2.IMWRITE_JPEG_QUALITY, 80])
    assert ok
    return buf.tobytes()


def test_capture_lands_in_its_category_folder(tmp_path):
    rec = EvidenceRecorder(str(tmp_path), pre_seconds=0.15, post_seconds=0.15)
    rec.offer(_jpeg(50))
    handle = rec.capture({"message": "HUMAN DETECTED", "persons": 2},
                         category="human_detections", cooldown=0)
    assert handle and handle["category"] == "human_detections"
    assert os.path.dirname(handle["jpg"]) == os.path.join(str(tmp_path), "human_detections")
    assert os.path.basename(handle["jpg"]).startswith("human_")
    for i in range(4):
        rec.offer(_jpeg(80 + i * 10))
        time.sleep(0.05)
    rec.wait(8)
    assert os.path.isfile(handle["jpg"])
    sidecar = os.path.join(str(tmp_path), "human_detections", handle["base"] + ".json")
    assert os.path.isfile(sidecar)
    data = json.loads(open(sidecar, encoding="utf-8").read())
    assert data["alarm"]["message"] == "HUMAN DETECTED"
    assert data["photo"].endswith(".jpg")


def test_categories_do_not_block_each_other_and_keep_prefixes(tmp_path):
    rec = EvidenceRecorder(str(tmp_path), pre_seconds=0.1, post_seconds=0.1)
    rec.offer(_jpeg(60))
    human = rec.capture({"message": "HUMAN DETECTED"}, category="human_detections", cooldown=0)
    alert = rec.capture({"message": "SYSTEM ALERT"}, category="system_alerts", cooldown=0)
    assert human and alert
    assert os.path.basename(alert["jpg"]).startswith("alert_")
    # a second capture in the same category still honours its cooldown
    assert rec.capture({"message": "HUMAN DETECTED"}, category="human_detections") is None
    rec.wait(8)
