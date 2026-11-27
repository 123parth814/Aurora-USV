"""Gun-threat pipeline: sensitivity mapping, false-positive guard, evidence capture."""
import json
import math
import os
import time

import cv2
import numpy as np
import pytest

from aurora.detector import (DEFAULT_SENSITIVITY, aim_candidates, gun_signature, tuning)
from aurora.evidence import EvidenceRecorder
from conftest import CLIP

W, H = 1280, 720
SKIN = (112, 140, 190)
METAL = (30, 28, 26)


# ---------------------------------------------------------------- synthetic subject
def _scene(bg=200, clutter=True):
    img = np.zeros((H, W, 3), np.uint8)
    img[:, :, :] = np.linspace(bg, bg * 0.6, H)[:, None, None]
    img = np.clip(img + np.random.default_rng(3).normal(0, 3, img.shape), 0, 255).astype(np.uint8)
    if clutter:
        img[90:420, 250:400] = (34, 30, 28)
        img[430:470, 520:980] = (46, 40, 34)
    return img


def subject(item="none", head=52.0, pheight=410.0, dark_clothes=True, bg=200, clutter=True):
    """A person ~4 m away with the right arm driven into the lens, holding `item`."""
    img = _scene(bg, clutter)
    sh = np.array([680.0, 240.0])
    shoulder_w = pheight * 0.45 / 1.7
    reach = 1.55 * shoulder_w
    aim = np.array([W / 2.0 - sh[0], H / 2.0 - sh[1]])
    aim = aim / np.linalg.norm(aim)
    wrist = sh + aim * (0.30 * reach)                  # foreshortened: pointing at us
    elbow = sh + aim * 0.30 * reach * 0.55 + np.array([2.0, -3.0])

    kps = np.zeros((17, 2))
    kps[0] = (640, 190)
    kps[3], kps[4] = (640 - head * 0.45, 192), (640 + head * 0.45, 192)
    kps[1], kps[2] = (628, 178), (652, 178)
    kps[5], kps[6] = (sh[0] - shoulder_w, sh[1]), sh
    kps[7] = elbow + np.array([-shoulder_w * 1.4, 0.1 * reach])
    kps[8] = elbow
    kps[9] = wrist + np.array([-shoulder_w * 1.6, 0.2 * reach])
    kps[10] = wrist
    hips = np.array([sh[0] - shoulder_w * 0.5, sh[1] + pheight * 0.32])
    kps[11], kps[12] = hips, hips + np.array([shoulder_w, 0])
    for i, dx in ((13, -4), (14, 4), (15, -6), (16, 6)):
        kps[i] = hips + np.array([dx + (shoulder_w if i % 2 == 0 else 0),
                                  pheight * (0.35 if i < 15 else 0.7)])
    kconf = np.full(17, 0.9)

    cloth = (48, 44, 40) if dark_clothes else (150, 145, 140)
    cv2.ellipse(img, (int(kps[0][0]), int(kps[0][1] - head * 0.4)),
                (int(head * 0.5), int(head * 0.72)), 0, 0, 360, SKIN, -1)
    cv2.rectangle(img, (int(hips[0] - 6), int(sh[1] - shoulder_w * 0.3)),
                  (int(hips[0] + shoulder_w + 6), int(hips[1] + 10)), cloth, -1)
    cv2.line(img, tuple(elbow.astype(int)), tuple(wrist.astype(int)), SKIN, max(5, int(head * 0.3)))
    cv2.ellipse(img, tuple(wrist.astype(int)), (int(head * 0.30), int(head * 0.26)),
                0, 0, 360, SKIN, -1)

    grip = wrist + aim * head * 0.12

    def bar(length, thick, off=0.0, vert=False):
        d = np.array([-aim[1], aim[0]]) if vert else aim
        a, b = grip + d * (off - length / 2.0), grip + d * (off + length / 2.0)
        cv2.line(img, tuple(a.astype(int)), tuple(b.astype(int)), METAL, max(2, int(thick)))

    if item == "revolver":                       # muzzle into the lens, grip below the hand
        cv2.circle(img, tuple(grip.astype(int)), int(head * 0.16), (14, 12, 12), -1)
        cv2.circle(img, tuple(grip.astype(int)), int(head * 0.16), (120, 118, 118), 2)
        bar(head * 0.55, head * 0.22, off=-head * 0.30, vert=True)
    elif item == "rifle":
        bar(head * 1.5, head * 0.18, off=head * 0.7)
    return img, kps, kconf, pheight


def best_score(img, kps, kconf, pheight, sens):
    t = tuning(sens)
    scores = [gun_signature(img, c["wrist"], c["elbow"], c["head"], t, c.get("chest"))
              for c in aim_candidates(kps, kconf, pheight, W, H, t)]
    return (max([s for s, _ in scores], default=0.0), t["gun_min"], scores)


# ---------------------------------------------------------------- sensitivity slider
def test_slider_maps_monotonically():
    strict, mid, loose = tuning(0.0), tuning(DEFAULT_SENSITIVITY), tuning(1.0)
    assert strict["gun_min"] > mid["gun_min"] > loose["gun_min"]
    assert strict["aim_max_deg"] < mid["aim_max_deg"] < loose["aim_max_deg"]
    assert strict["confirm_passes"] >= mid["confirm_passes"] >= loose["confirm_passes"]
    assert strict["local_dark_c"] > loose["local_dark_c"]          # stricter local contrast
    for t in (strict, mid, loose):
        assert 0 < t["gun_min"] <= 1 and t["kp_min"] > 0 and t["min_person_h"] > 0


def test_slider_clamps_out_of_range():
    assert tuning(-3)["sensitivity"] == 0.0
    assert tuning(9)["sensitivity"] == 1.0


# ---------------------------------------------------------------- detection behaviour
@pytest.mark.parametrize("sens", [0.45, 0.7, 0.9])
def test_bare_hand_aimed_at_the_camera_never_arms(sens):
    img, kps, kc, ph = subject(item="none")
    score, gun_min, _ = best_score(img, kps, kc, ph, sens)
    assert score < gun_min, f"bare hand armed the alarm at sensitivity {sens}: {score}"


def test_bare_hand_stays_quiet_in_bad_light():
    for kw in (dict(bg=70), dict(bg=210, clutter=False, dark_clothes=False)):
        img, kps, kc, ph = subject(item="none", **kw)
        score, gun_min, _ = best_score(img, kps, kc, ph, 0.7)
        assert score < gun_min, f"{kw} -> {score}"


@pytest.mark.parametrize("item", ["revolver", "rifle"])
def test_gun_at_arms_length_arms_the_alarm(item):
    img, kps, kc, ph = subject(item=item)
    score, gun_min, _ = best_score(img, kps, kc, ph, DEFAULT_SENSITIVITY)
    assert score >= gun_min, f"{item} read {score:.2f}, needed {gun_min:.2f}"


def test_signature_survives_keypoint_jitter():
    """Pose keypoints wander between frames; the reading must not collapse."""
    img, kps, kc, ph = subject(item="revolver")
    base, gun_min, _ = best_score(img, kps, kc, ph, DEFAULT_SENSITIVITY)
    for dx, dy in ((10, -8), (-9, 7), (4, 11)):
        j = kps.copy()
        j[10] += np.array([dx, dy])
        score, _, _ = best_score(img, j, kc, ph, DEFAULT_SENSITIVITY)
        assert score >= gun_min * 0.85, f"jitter ({dx},{dy}) dropped {base:.2f} to {score:.2f}"


def test_corridor_outside_the_frame_is_vetoed():
    """A hand at the very edge gives a cropped, meaningless window."""
    img, kps, kc, ph = subject(item="revolver")
    t = tuning(DEFAULT_SENSITIVITY)
    wrist = np.array([12.0, H - 14.0])
    score, info = gun_signature(img, wrist, wrist - np.array([40.0, -10.0]), 52.0, t)
    assert score < t["gun_min"]
    assert info.get("veto") or info.get("reason")


# ---------------------------------------------------------------- stage 1 geometry
def test_side_on_and_lowered_arms_are_not_candidates():
    img, kps, kc, ph = subject(item="revolver")
    t = tuning(DEFAULT_SENSITIVITY)
    assert aim_candidates(kps, kc, ph, W, H, t), "aimed arm should be a candidate"
    side = kps.copy()
    side[10] = side[6] + np.array([1.9 * 1.55 * (ph * 0.45 / 1.7), -8])   # full-length, sideways
    assert not aim_candidates(side, kc, ph, W, H, t)
    down = kps.copy()
    down[10] = np.array([690.0, H - 6])                                   # hand hanging at the floor
    assert not aim_candidates(down, kc, ph, W, H, t)
    assert not aim_candidates(kps, kc * 0.05, ph, W, H, t)                # model is guessing
    assert not aim_candidates(kps, kc, 60.0, W, H, t)                     # person too small in frame
    assert aim_candidates(None, kc, ph, W, H, t) == []


# ---------------------------------------------------------------- real footage guard
def test_real_footage_of_people_never_arms_the_gun_alarm(detector):
    """Regression guard: ordinary crowds must not trigger the siren."""
    cap = cv2.VideoCapture(CLIP)
    checked = armed = 0
    t = tuning(0.85)                                  # deliberately over-sensitive
    while checked < 12:
        ok, frame = cap.read()
        if not ok:
            break
        checked += 1
        h, w = frame.shape[:2]
        for (_x1, _y1, _x2, y2, _c, kps, kconf) in detector.pose_detect(frame, 0.3):
            for c in aim_candidates(kps, kconf, y2 - _y1, w, h, t):
                score, _info = gun_signature(frame, c["wrist"], c["elbow"], c["head"], t,
                                             c.get("chest"))
                armed += bool(score >= t["gun_min"])
    cap.release()
    assert checked >= 4, "fixture clip unreadable"
    assert armed == 0, f"{armed} gun alarms on innocent footage"


# ---------------------------------------------------------------- evidence capture
def _jpeg(tint):
    f = np.full((240, 320, 3), tint, np.uint8)
    cv2.rectangle(f, (20, 20), (120, 120), (200, 40, 40), -1)
    ok, buf = cv2.imencode(".jpg", f, [cv2.IMWRITE_JPEG_QUALITY, 80])
    assert ok
    return buf.tobytes()


def test_evidence_recorder_writes_photo_clip_and_sidecar(tmp_path):
    rec = EvidenceRecorder(str(tmp_path), pre_seconds=0.2, post_seconds=0.2)
    done = {}
    for i in range(4):
        rec.offer(_jpeg(40 + i * 8))
        time.sleep(0.06)
    handle = rec.capture({"message": "gun aimed", "sensitivity": 0.45},
                         on_done=lambda saved: done.update(saved))
    assert handle
    for i in range(4):
        rec.offer(_jpeg(90 + i * 8))
        time.sleep(0.06)
    rec.wait(8)
    assert done, "on_done callback never fired"
    photo = done["jpg"]
    assert os.path.isfile(photo) and open(photo, "rb").read(2) == b"\xff\xd8"
    clip = done["clip"]
    assert clip and os.path.isfile(clip) and os.path.getsize(clip) > 0
    cap = cv2.VideoCapture(clip)
    n = 0
    while cap.read()[0]:
        n += 1
    cap.release()
    assert n >= 4, f"clip has only {n} frames"
    side = tmp_path / (handle["base"] + ".json")
    assert side.is_file()
    rec_json = json.loads(side.read_text(encoding="utf-8"))
    assert rec_json["alarm"]["message"] == "gun aimed"
    assert rec_json["photo"] == photo and rec_json["clip"] == clip
    assert rec.count == 1 and not rec.busy


def test_evidence_respects_the_switch_and_cooldown(tmp_path):
    rec = EvidenceRecorder(str(tmp_path), pre_seconds=0.1, post_seconds=0.1)
    rec.enabled = False
    assert rec.capture({"message": "x"}) is None
    rec.enabled = True
    rec.offer(_jpeg(60))
    assert rec.capture({"message": "x"}) is not None
    assert rec.capture({"message": "x"}) is None, "cooldown must swallow the repeat"
    rec.wait(8)


def test_engine_exposes_the_slider_and_records_evidence(engine, tmp_path):
    from aurora import paths
    engine.recorder.out_dir = str(tmp_path)
    assert engine.status()["gun_sensitivity"] == DEFAULT_SENSITIVITY
    engine.set_sensitivity(0.9)
    s = engine.status()
    assert s["gun_sensitivity"] == 0.9 and s["tune"]["gun_min"] < tuning(0.45)["gun_min"]
    assert engine.sensitivity_label() == "high"
    engine.set_sensitivity(4)                       # clamped, never rejected
    assert engine.status()["gun_sensitivity"] == 1.0
    engine.set_record_evidence(False)
    assert engine.status()["evidence"]["enabled"] is False
    assert paths.EVIDENCE_DIR


# ---------------------------------------------------------------- hand-shaped false positives
def _hand_scene_with(kind: str):
    """A bare hand aimed at the lens, plus one thing a hand really produces:
    a dark slot between two fingers, or a phone-shaped slab held flat."""
    img, kps, kc, ph = subject(item="none")
    wrist, sh = kps[10], kps[6]
    aim = wrist - sh
    aim = aim / np.linalg.norm(aim)
    perp = np.array([-aim[1], aim[0]])
    head = 52.0
    if kind == "finger-gap":
        a = wrist + aim * head * 0.02
        b = wrist + aim * head * 0.85
        cv2.line(img, tuple(a.astype(int)), tuple(b.astype(int)), (25, 22, 20), max(3, int(head * 0.05)))
    elif kind == "phone":
        c = wrist + aim * head * 0.35
        pts = np.array([c + perp * head * 0.45, c + aim * head * 0.55 + perp * head * 0.30,
                        c + aim * head * 0.55 - perp * head * 0.30, c - perp * head * 0.45])
        cv2.fillPoly(img, [pts.astype(np.int32)], (18, 16, 15))
    return img, kps, kc, ph


@pytest.mark.parametrize("kind", ["finger-gap", "phone"])
@pytest.mark.parametrize("sens", [0.45, 0.9])
def test_hand_shadows_and_flat_objects_never_arm(kind, sens):
    img, kps, kc, ph = _hand_scene_with(kind)
    score, gun_min, _ = best_score(img, kps, kc, ph, sens)
    assert score < gun_min, f"{kind} armed the alarm at sensitivity {sens}: {score} >= {gun_min}"


def test_revolver_arms_at_high_sensitivity_too():
    img, kps, kc, ph = subject(item="revolver")
    score, gun_min, _ = best_score(img, kps, kc, ph, 0.85)
    assert score >= gun_min, f"revolver read {score:.2f}, needed {gun_min:.2f} at 0.85"
