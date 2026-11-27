"""Detection state vs. alert state: arming, temporal confirmation, clearing.

These drive the engine's threat state machine directly, so the timing rules are
checked without a camera. Every bug guarded against here was a variant of "an
alarm that could not end": a hold refreshed by a branch it never decayed in,
pose verdicts painted onto later frames, and a notification that kept buzzing
after the evidence was gone.
"""
import json
import os
import queue
import time

import numpy as np
import pytest

import aurora.engine as engmod
from aurora.engine import Engine

SENSITIVITY = 0.75          # -> confirm_passes = 2, warn_passes = 1


class StubDetector:
    """Just enough of the Detector interface for the state machine."""

    def __init__(self):
        self.state, self.message, self.progress = "ready", "stub", 1.0
        self.pose_state, self.pose_message = "ready", "stub"
        self._pose = True

    @property
    def ready(self):
        return True

    @property
    def pose_ready(self):
        return self._pose

    def ensure_pose(self):
        pass

    def start_loading(self):
        pass

    def pose_detect(self, frame, conf=0.30, boxes=None):
        return []


@pytest.fixture
def engine_stub(tmp_path, monkeypatch):
    """An Engine with its worker threads stopped and the clocks scaled down,
    so the state machine is driven by the test and runs in milliseconds."""
    monkeypatch.setattr(engmod, "GUN_HOLD_S", 0.30)
    monkeypatch.setattr(engmod, "AIM_HOLD_S", 0.30)
    monkeypatch.setattr(engmod, "ALERT_MIN_ON_S", 0.0)
    monkeypatch.setattr(engmod, "ALERT_DOWN_S", 0.10)
    monkeypatch.setattr(engmod, "FLAG_TTL_S", 0.20)
    monkeypatch.setattr(engmod, "RESULT_STALE_S", 0.20)
    cfg = json.loads(json.dumps({
        "gun_detect": True, "gun_sensitivity": SENSITIVITY, "detect_enabled": True,
        "record_evidence": False, "confidence": 0.35}))
    e = Engine(cfg, StubDetector(), str(tmp_path / "config.json"))
    e._shutdown.set()
    for cv in (e._raw_cv, e._jpeg_cv, e._threat_cv):
        with cv:
            cv.notify_all()
    for t in (e._infer_thread, e._threat_thread):
        t.join(timeout=3)
    return e


def drain(q):
    out = []
    while True:
        try:
            out.append(q.get_nowait())
        except queue.Empty:
            return out


def arm(e):
    """Two confirmed gun passes: what the pose worker does on real evidence."""
    e._bump(True, True)
    e._bump(True, True)


def settle_until_calm(e, tries=4):
    """Run the alert tick the way the worker thread would, until it settles."""
    for _ in range(tries):
        e._threat_watchdog(time.monotonic())
        e._settle_alert(time.monotonic())
        if e.alert_snapshot()["level"] == "none":
            return
        time.sleep(0.05)


# ---------------------------------------------------------------- arming
def test_a_single_hit_does_not_arm_confirmation_is_required(engine_stub):
    """The old code armed on the first blob because the hold counted as proof.
    confirm_passes must actually gate arming."""
    e = engine_stub
    e._bump(True, False)                       # an arm aimed at the lens, no gun
    assert e.status()["threat"]["level"] != "gun"
    e._bump(True, True)                        # first gun reading
    assert e.status()["threat"]["level"] != "gun", "armed on one unconfirmed pass"
    assert e._gun_armed_until == 0.0, "a hold was granted without a confirmed verdict"
    e._bump(True, True)                        # second, confirmed
    assert e.status()["threat"]["level"] == "gun"
    assert e.alert_snapshot()["level"] == "gun"


# ---------------------------------------------------------------- clearing
def test_alarm_clears_when_the_evidence_stops(engine_stub):
    """The latched-alarm regression: with nothing seen at all, the old hold was
    never decremented, so an armed threat outlived the frame that raised it."""
    e = engine_stub
    q = e.alerts.subscribe()
    arm(e)
    assert e.alert_snapshot()["level"] == "gun"
    drain(q)
    for _ in range(6):
        e._bump(False, False)
        time.sleep(0.06)                       # past GUN_HOLD_S
    assert e.status()["threat"]["level"] == "none", "detection still claims a gun with no proof"
    settle_until_calm(e)
    a = e.alert_snapshot()
    assert a["level"] == "none" and a["siren"] is False and a["active"] is False
    assert [m["level"] for m in drain(q)] == ["none"], "the browser must be told to stop"


def test_alert_survives_one_dropped_pass_but_not_sustained_calm(engine_stub):
    """Anti-chatter: one failed pose pass must not cut the siren off and
    re-arm it a moment later, which the operator hears as random buzzing."""
    e = engine_stub
    arm(e)
    e._set_threat("none", "")                  # a single pass found nothing
    e._settle_alert()
    assert e.alert_snapshot()["level"] == "gun", "alert dropped on one miss"
    e._set_threat("gun", engmod.NOTE_GUN)      # evidence returns
    e._settle_alert()
    assert e.alert_snapshot()["level"] == "gun"
    e._set_threat("none", "")
    settle_until_calm(e)
    assert e.alert_snapshot()["level"] == "none"


def test_alert_is_republished_only_on_real_transitions(engine_stub):
    """Sound keys off these publications, so one publish per real state change
    is what keeps the buzzer from firing on every frame."""
    e = engine_stub
    q = e.alerts.subscribe()
    arm(e)
    for _ in range(10):                        # the worker ticks many times
        e._settle_alert(time.monotonic())
    assert [m["level"] for m in drain(q)] == ["aim", "gun"], "steady state must not re-publish"
    e._bump(True, True)
    assert [m["level"] for m in drain(q)] == [], "a still-armed alert must stay silent"


# ---------------------------------------------------------------- stale results
def test_pose_flag_expires_instead_of_painting_later_boxes_red(engine_stub):
    box = (100, 100, 200, 400)
    e = engine_stub
    e._flag_boxes = [(box, "gun")]
    e._flags_t = time.monotonic()
    assert e._flags_for([box + (0.9,)]) == {0: "gun"}
    e._flags_t = time.monotonic() - 0.5         # older than FLAG_TTL_S
    assert e._flags_for([box + (0.9,)]) == {}, "stale verdict still paints the frame"


def test_boxes_return_to_green_once_the_alert_clears(engine_stub):
    e = engine_stub
    arm(e)
    assert "gun" in (e.alert_snapshot()["level"],)
    for _ in range(6):
        e._bump(False, False)
        time.sleep(0.06)
    settle_until_calm(e)
    frame_boxes = [(100, 100, 200, 400, 0.9)]
    assert e._flags_for(frame_boxes) == {}
    assert e.alert_snapshot()["level"] == "none"


def test_signature_reading_is_not_reported_after_it_ages_out(engine_stub):
    """The dashboard meter must not sit on an old 'armed' reading."""
    e = engine_stub
    e._last_sig = {"score": 0.9, "kind": "muzzle"}
    e._flags_t = time.monotonic()
    assert e.status()["signature"]["score"] == 0.9
    e._flags_t = time.monotonic() - 0.5
    assert e.status()["signature"] is None


def test_a_pose_pass_overwrites_the_previous_reading(engine_stub):
    """No candidate arms on this pass: the last frame's gun reading is gone."""
    e = engine_stub
    e._last_sig = {"score": 0.9}
    e._flag_boxes = [((0, 0, 5, 5), "gun")]
    e._threat_pass(np.zeros((200, 200, 3), np.uint8), [(0, 0, 100, 190, 0.9)])
    assert e._last_sig is None, "a quiet pass kept the old reading alive"
    assert e._flag_boxes == []


# ---------------------------------------------------------------- stalled workers
def test_stalled_pose_worker_force_clears_the_alert(engine_stub):
    """Model still loading, inference throwing, or the camera hung: no verdicts
    arrive at all. The stall path must clear, not wait for a refreshed hold."""
    e = engine_stub
    q = e.alerts.subscribe()
    arm(e)
    drain(q)
    e._pass_done_t = time.monotonic() - 10
    e._threat_watchdog(time.monotonic())
    assert e.status()["threat"]["level"] == "none"
    e._settle_alert(time.monotonic())
    assert e.alert_snapshot()["level"] == "none"
    assert [m["level"] for m in drain(q)] == ["none"]


def test_pose_model_down_does_not_fake_a_fresh_pass(engine_stub):
    e = engine_stub
    arm(e)
    e.det._pose = False                        # the pose model goes away
    e._pass_done_t = time.monotonic() - 10
    e._threat_pass(np.zeros((200, 200, 3), np.uint8), [(0, 0, 100, 190, 0.9)])
    assert e._pass_done_t < time.monotonic() - 5, "an early return must not refresh the pass clock"
    e._threat_watchdog(time.monotonic())
    assert e.status()["threat"]["level"] == "none"


def test_stopping_the_stream_silences_the_alert(engine_stub):
    """reset_threat() used to change the server state without publishing, so a
    client listening for transitions kept buzzing after the source was stopped."""
    e = engine_stub
    q = e.alerts.subscribe()
    arm(e)
    drain(q)
    e.reset_threat()
    assert e.alert_snapshot()["level"] == "none"
    assert [m["level"] for m in drain(q)] == ["none"]


def test_watchdog_leaves_a_quiet_system_alone(engine_stub):
    e = engine_stub
    e._pass_done_t = time.monotonic() - 100
    e._threat_watchdog(time.monotonic())
    assert e.status()["threat"]["level"] == "none"
    assert drain(e.alerts.subscribe()) == []


# ---------------------------------------------------------------- api surface
def test_operator_acknowledgement_silences_until_the_level_changes(engine_stub):
    """Acknowledge silences the notification, not the detection."""
    e = engine_stub
    arm(e)
    assert e.alert_snapshot()["level"] == "gun"
    assert e.alert_snapshot()["siren"] is True
    snap = e.acknowledge_alert()
    assert snap["acknowledged"] is True and snap["siren"] is False
    assert snap["active"] is True, "acknowledging must not clear the detection"
    assert e.alert_snapshot()["level"] == "gun"
    # a new alert episode needs its own acknowledgement
    e._set_threat("aim", engmod.NOTE_AIM)
    e._settle_alert(force=True)
    assert e.alert_snapshot()["level"] == "aim"
    assert e.alert_snapshot()["acknowledged"] is False


def test_detection_and_alert_are_reported_separately(engine_stub):
    e = engine_stub
    arm(e)
    s = e.status()
    assert s["threat"]["level"] == "gun" and s["alert"]["level"] == "gun"
    assert s["alert"]["active"] is True and s["alert"]["siren"] is True
    assert s["alert"]["since"] and s["threat"]["since"]
    assert s["threat"]["age_s"] is not None
    e._threat_state = "none"                   # detection drops; the alert is running down
    s = e.status()
    assert s["threat"]["level"] == "none" and s["alert"]["level"] == "gun"


def test_status_states_the_model_has_no_firearm_class(engine_stub):
    assert "no firearm class" in engine_stub.status()["weapon_model"]


# ---------------------------------------------------------------- the real model
@pytest.mark.skipif(not os.path.isfile(os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "models", "yolo11n.pt")),
        reason="weights not downloaded")
def test_loaded_model_cannot_detect_a_pistol():
    """Root cause of "a visible pistol is sometimes not detected", recorded as a
    guard: YOLO11n is COCO-80 with no firearm class and the pose model has a
    single class. The weapon reading here is a heuristic, never recognition."""
    from ultralytics import YOLO
    from aurora import paths
    names = {str(v).lower() for v in YOLO(paths.MODEL_PATH).names.values()}
    assert "person" in names
    assert not names & {"gun", "pistol", "handgun", "revolver", "rifle", "firearm", "weapon"}
    pose_names = {str(v).lower() for v in YOLO(paths.POSE_MODEL_PATH).names.values()}
    assert not pose_names & {"gun", "pistol", "person_weapon", "firearm"}
