"""Core runtime: video source thread, single inference thread, shared status.

Adds to the original engine:
  * rotation control (the on-board Pi camera can be mounted upside down /
    sideways; the dashboard has one button that rotates the video in 90°
    steps) - applied BEFORE inference so boxes stay aligned;
  * gun-threat pipeline: throttled pose inference finds arms pointed into the
    lens, a wrist-region barrel signature decides gun vs. empty hand, and a
    hysteresis state machine (CLEAR -> POINTING -> ARMED) drives the dashboard
    alarm. One slider (gun_sensitivity) moves every threshold at once;
  * evidence capture: entering ARMED saves a photo and a short clip to disk
    from a background thread, so the inference loop never waits on the disk;
  * a broadcaster that pushes threat transitions to the dashboard the moment
    they happen instead of waiting for its next poll.
"""
import collections
import datetime as dt
import logging
import os
import queue
import threading
import time

import cv2
import numpy as np

from . import config as cfgmod
from . import devices, paths
from .detector import DEFAULT_SENSITIVITY, aim_candidates, gun_signature, tuning
from .evidence import EvidenceRecorder, list_evidence
from .mjpeg import MjpegError, MjpegReader

log = logging.getLogger("aurora.engine")

VIDEO_EXT = (".mp4", ".avi", ".mov", ".mkv", ".m4v", ".webm", ".wmv")
# BGR colours
GREEN, AMBER, RED = (90, 220, 120), (40, 170, 255), (60, 60, 240)

ROT_CODES = {90: cv2.ROTATE_90_CLOCKWISE, 180: cv2.ROTATE_180,
             270: cv2.ROTATE_90_COUNTERCLOCKWISE}
MAX_FRAME_W = 1024            # dashboard feed width: 1280 made the CPU encode lag

# threat hysteresis: consecutive pose passes needed to arm
POSE_INTERVAL = 0.6          # seconds between pose passes (CPU saver)
POSE_INTERVAL_FAST = 0.28    # once an arm is a candidate: confirm it quickly
# Every threat verdict is bounded in time. A hold that is only ever *refreshed*
# by fresh evidence is what makes an alarm able to end; the previous counter
# could be kept alive by a branch it never decayed in, so an armed threat stuck
# on until the stream was restarted.
GUN_HOLD_S = 2.0             # a confirmed gun verdict survives this long without proof
AIM_HOLD_S = 2.0             # same for the pointing verdict
FLAG_TTL_S = 1.5             # a pose verdict may not paint later frames past this
RESULT_STALE_S = 4.0         # no completed pose pass for this long: the evidence is gone
ALERT_DOWN_S = 1.5           # calm must hold this long before the alert steps down
ALERT_MIN_ON_S = 1.2         # but never steps down sooner than this after arming

# Detection verdicts (what the pipeline measures) and the wording shown to the
# operator are kept separate. YOLO11n ships the 80 COCO classes, none of which
# is a firearm, and the pose model has a single class ("person"): neither can
# detect a pistol. The weapon reading below is an aim-geometry + wrist-blob
# heuristic, so it is labelled "possible" and never claimed as recognition.
NOTE_GUN = "Possible weapon aimed at the camera"
NOTE_AIM = "Person pointing an arm at the camera"

# Timeline severity vocabulary. Ordinary human detection is NORMAL (green), not
# a threat: only an unverified weapon prediction is 'detection' (orange) and
# only hardware/system failure is 'critical' (red).
KIND_SEVERITY = {
    "detect": "normal", "clear": "normal", "system": "normal", "connect": "normal",
    "startup": "normal", "warn": "warning", "gun": "detection", "aim": "warning",
    "firearm": "detection", "error": "critical", "critical": "critical", "sonar": "warning",
}

CAM_IP_TTL = 30.0        # re-resolve a .local camera address at most this often


def now_str():
    return dt.datetime.now().strftime("%H:%M:%S")


def now_iso(ts: float = None) -> str:
    return dt.datetime.fromtimestamp(ts or time.time()).isoformat(timespec="seconds")


class Broadcaster:
    """Tiny in-process pub/sub so the dashboard hears about alarms instantly."""

    def __init__(self):
        self._subs = set()
        self._lock = threading.Lock()

    def subscribe(self) -> queue.Queue:
        q = queue.Queue(maxsize=32)
        with self._lock:
            self._subs.add(q)
        return q

    def unsubscribe(self, q):
        with self._lock:
            self._subs.discard(q)

    def publish(self, payload: dict):
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(payload)
            except queue.Full:
                pass                # a stalled browser tab must not slow Aurora


def find_sample():
    try:
        for n in sorted(os.listdir(paths.SAMPLE_DIR)):
            if n.lower().endswith(VIDEO_EXT):
                return os.path.join(paths.SAMPLE_DIR, n)
    except OSError:
        pass
    return None


def placeholder_jpeg(text: str, sub: str = "", quality: int = 80) -> bytes:
    img = np.full((540, 960, 3), (28, 22, 16), np.uint8)
    cv2.putText(img, text, (60, 260), cv2.FONT_HERSHEY_SIMPLEX, 1.4, (60, 190, 255), 3, cv2.LINE_AA)
    if sub:
        cv2.putText(img, sub, (60, 310), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (170, 160, 150), 1, cv2.LINE_AA)
    return cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, quality])[1].tobytes()


def _iou(a, b):
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    ix = max(0.0, min(ax2, bx2) - max(ax1, bx1))
    iy = max(0.0, min(ay2, by2) - max(ay1, by1))
    inter = ix * iy
    if inter <= 0:
        return 0.0
    aa = (ax2 - ax1) * (ay2 - ay1)
    ab = (bx2 - bx1) * (by2 - by1)
    return inter / (aa + ab - inter)


LEVEL_RANK = {"none": 0, "aim": 1, "gun": 2}


def _rank(level: str) -> int:
    """Severity order, so the alert gate can tell escalation from de-escalation."""
    return LEVEL_RANK.get(level, 0)


class Engine:
    def __init__(self, cfg: dict, detector, config_path: str = None,
                 store=None, sonar=None, firearm=None):
        self.cfg = cfg
        self.config_path = config_path
        self.det = detector
        self.store = store              # optional EventStore (SQLite)
        self.sonar = sonar              # optional SonarManager
        self.firearm = firearm          # optional FirearmDetector
        self._lock = threading.RLock()

        # source state
        self.src_type = "none"      # none | webcam | file | stream
        self.src_value = ""
        self.src_state = "stopped"  # stopped | connecting | connected | reconnecting | error | ended
        self.src_error = ""
        self.src_info = ""
        self.running = False
        self.auto_note = ""
        self._gen = 0
        self._reader = None
        self._stop_evt = threading.Event()
        self._active_conn = None

        # bounded buffers (size 1 each: always the newest frame)
        self._raw = None
        self._raw_seq = 0
        self._raw_cv = threading.Condition()
        self._jpeg = None
        self._jpeg_seq = 0
        self._jpeg_cv = threading.Condition()

        # telemetry
        self.persons = 0
        self.max_conf = 0.0
        self.infer_fps = 0.0
        self.infer_ms = 0.0
        self.frames_processed = 0
        self.last_detection = None
        self.last_detection_ts = None
        self.last_frame_epoch = None      # newest displayed frame (camera heartbeat)
        self.frame_size = None
        self._times = collections.deque(maxlen=20)
        # queued evidence captures: (category, meta, cooldown, requested_at)
        self._capture_queue = collections.deque(maxlen=4)
        self._human_capture_at = 0.0
        self._system_capture_at = 0.0
        self._firearm_tick = 0
        self._cam_ip = ""
        self._cam_ip_at = 0.0
        self._events = collections.deque(maxlen=300)
        self._ev_id = 0
        self._last_count = 0
        self._last_ev_time = 0.0
        self._infer_err_logged = False

        # gun-threat pipeline: DETECTION state (what the sensors say, right now)
        self._threat_state = "none"      # none | aim | gun
        self._threat_note = ""
        self._threat_since = None        # wall time
        self._last_pose_t = 0.0
        self._aim_streak = 0
        self._gun_streak = 0
        self._aim_armed_until = 0.0        # monotonic deadlines: set only once confirmed
        self._gun_armed_until = 0.0
        self._pass_done_t = 0.0          # last *completed* pose pass (watchdog)
        self._flag_boxes = []            # [(pose box, "aim" | "gun")] matched to detections by IoU
        self._flags_t = 0.0
        self._tune = tuning(cfg.get("gun_sensitivity", DEFAULT_SENSITIVITY))
        self._last_sig = None            # newest gun_signature() measurement, for tuning in the field
        self._sig_best = 0.0
        self._pose_ms = 0.0
        # UI / audio NOTIFICATION state: follows detection with its own rules,
        # so a flickering verdict cannot chatter the buzzer or leave the red box
        # painted on a frame that no longer shows anything.
        self._alert_level = "none"
        self._alert_note = ""
        self._alert_since = None         # wall time, for display
        self._alert_changed_t = 0.0      # monotonic, for the anti-chatter rules
        self._alert_down_t = None        # when a step-down was first requested
        self._ack_level = "none"         # operator acknowledged this alert level
        self._raw_times = collections.deque(maxlen=40)   # camera arrival times
        self.alerts = Broadcaster()
        self.recorder = EvidenceRecorder(paths.EVIDENCE_DIR, enabled=bool(cfg.get("record_evidence", True)))
        self._capture_pending = None     # armed-threat capture, flushed once the frame is encoded
        # newest frame for the threat worker; the video path never waits on pose
        self._threat_in = None
        self._threat_seq = 0
        self._threat_cv = threading.Condition()

        self._shutdown = threading.Event()
        self._infer_thread = threading.Thread(target=self._infer_loop, name="inference", daemon=True)
        self._infer_thread.start()   # the ONLY inference thread, created once
        self._threat_thread = threading.Thread(target=self._threat_loop, name="threat", daemon=True)
        self._threat_thread.start()   # pose/gun analysis runs beside the video, never inside it

    # ------------------------------------------------------------------ events
    def event(self, kind: str, msg: str, source: str = "SYSTEM",
              confidence: float = None, severity: str = None):
        with self._lock:
            self._ev_id += 1
            self._events.append({"id": self._ev_id, "time": now_str(), "kind": kind, "msg": msg})
        log.info("event[%s] %s", kind, msg)
        sev = severity or KIND_SEVERITY.get(kind, "normal")
        if self.store is not None:
            self.store.add_event(kind, source, sev, msg, confidence)
        if kind == "firearm" and sev == "detection":
            self.alerts.publish({"type": "firearm", "message": msg, "severity": sev,
                                 "confidence": confidence, "time": now_str()})
        if sev == "critical":
            self._request_capture("system_alerts", {"message": msg, "severity": sev,
                                                    "source": source}, cooldown=60.0)

    def _request_capture(self, category: str, meta: dict, cooldown: float = 0.0):
        """Queue an evidence capture; the next encoded frame writes it.

        Frames are only captured while the recorder has something buffered, so
        a capture request can never conjure a photo of a camera that was never
        running (and the sidecar has no clip claim without a clip).
        """
        if not self.recorder.enabled or self.snapshot_jpeg() is None:
            return
        if category == "system_alerts":
            now = time.time()
            if now - self._system_capture_at < 20.0:
                return
            self._system_capture_at = now
        with self._lock:
            if len(self._capture_queue) >= self._capture_queue.maxlen:
                return
            self._capture_queue.append((category, dict(meta), cooldown))

    def events(self, since: int = 0):
        with self._lock:
            return [e for e in self._events if e["id"] > since]

    # ------------------------------------------------------------------ config
    def save_cfg(self):
        try:
            cfgmod.save(self.cfg, self.config_path)
        except Exception:
            log.exception("could not save config")

    def set_confidence(self, v: float):
        v = max(0.05, min(0.95, float(v)))
        self.cfg["confidence"] = v
        self.save_cfg()

    def set_detect(self, on: bool):
        self.cfg["detect_enabled"] = bool(on)
        self.save_cfg()
        self.event("system", "AI detection " + ("enabled" if on else "disabled"))

    def set_gun_detect(self, on: bool):
        self.cfg["gun_detect"] = bool(on)
        self.save_cfg()
        if on:
            self.det.ensure_pose()
            self.event("system", "Gun detection enabled")
        else:
            self.event("system", "Gun detection disabled")
        self.reset_threat()

    def set_sensitivity(self, v: float):
        """One 0..1 slider -> all gun-detection thresholds (see detector.tuning)."""
        v = max(0.0, min(1.0, float(v)))
        self.cfg["gun_sensitivity"] = round(v, 2)
        self._tune = tuning(v)
        self.save_cfg()
        self.reset_threat()
        self.event("system", f"Gun sensitivity {v:.2f} ({self.sensitivity_label()}) - "
                             f"arms on {self._tune['confirm_passes']} confirmed pass(es), "
                             f"signature >= {self._tune['gun_min']:.2f}")

    def sensitivity_label(self) -> str:
        s = self._tune["sensitivity"]
        return "strict" if s < 0.34 else ("high" if s > 0.67 else "balanced")

    def set_record_evidence(self, on: bool):
        self.cfg["record_evidence"] = bool(on)
        self.recorder.enabled = bool(on)
        self.save_cfg()
        self.event("system", "Evidence recording " + ("enabled" if on else "disabled"))

    def set_overlay(self, on: bool):
        self.cfg["overlay"] = bool(on)
        self.save_cfg()
        self.event("system", "Video view: " + ("AI annotated" if on else "original (no boxes)"))

    def set_demo_mode(self, on: bool):
        self.cfg["demo_mode"] = bool(on)
        self.save_cfg()
        self.event("system", "DEMO MODE " + ("enabled - sonar readings are simulated and labelled"
                                              if on else "disabled - live hardware only"))
        self.alerts.publish({"type": "mode", "demo": bool(on), "time": now_str()})

    def set_sonar_settings(self, update: dict) -> dict:
        if self.sonar is None:
            raise ValueError("Sonar subsystem is not running")
        return self.sonar.update_settings(update)

    def set_firearm_settings(self, update: dict) -> dict:
        if self.firearm is None:
            raise ValueError("Firearm subsystem is not running")
        cfg = self.firearm.configure(update)
        self.save_cfg()
        self.event("system", "Firearm model settings updated", source="AI")
        return cfg

    def connect_camera(self, host: str = None, port=None, stream_path: str = None) -> str:
        """Point the video source at the configured ESP32-CAM and start it."""
        cam = self.cfg.setdefault("camera", {})
        if host is not None:
            cam["host"] = cfgmod.normalize_host(host) if str(host).strip() else ""
        if port not in (None, ""):
            cam["port"] = cfgmod.normalize_port(port, 81)
        if stream_path:
            stream_path = str(stream_path).strip()
            cam["stream_path"] = stream_path if stream_path.startswith("/") else "/" + stream_path
        if not cam.get("host"):
            raise ValueError("Enter the ESP32-CAM IP address or hostname first.")
        url = devices.camera_stream_url(self.cfg)
        self.cfg["camera"]["message"] = ""
        self.save_cfg()
        self.set_source("stream", url)
        return url

    # ------------------------------------------------------------------ devices / history
    def sonar_status(self) -> dict:
        if self.sonar is not None:
            return self.sonar.status()
        return {"device": "AURORA_SONAR", "enabled": False, "mode": "off",
                "status": "DISABLED", "simulated": False, "live": False, "stale": True,
                "zone": "UNKNOWN", "distance_cm": None, "thresholds": {},
                "history": [], "error": "Sonar subsystem is not running"}

    def firearm_status(self) -> dict:
        if self.firearm is not None:
            return self.firearm.status()
        return {"enabled": False, "state": "idle", "message": "Firearm subsystem is not running",
                "classes": [], "detections": [], "device": "cpu"}

    def camera_status(self) -> dict:
        cam = self.cfg.get("camera", {}) or {}
        now = time.time()
        with self._lock:
            frame_ts = self.last_frame_epoch
            size = self.frame_size
        online = (self.running and self.src_state == "connected"
                  and frame_ts is not None and now - frame_ts < 5.0)
        with self._lock:
            times = list(self._raw_times)
        stream_fps = 0.0
        if len(times) >= 2 and times[-1] > times[0]:
            stream_fps = (len(times) - 1) / (times[-1] - times[0])
        host = (cam.get("host") or "").strip()
        if host and now - self._cam_ip_at > CAM_IP_TTL:
            self._cam_ip = devices.resolve(host).get("ip", "")
            self._cam_ip_at = now
        return {
            "device": "AURORA_CAM",
            "configured": bool(host),
            "host": host,
            "ip": self._cam_ip if host else "",
            "port": int(cam.get("port", 81)),
            "stream_path": cam.get("stream_path", "/stream"),
            "health_path": cam.get("health_path", "/health"),
            "stream_url": devices.camera_stream_url(self.cfg) if host else "",
            "online": bool(online),
            "state": self.src_state,
            "mode": self.mode,
            "fps": round(stream_fps, 1) if online else 0.0,
            "last_frame": now_iso(frame_ts) if frame_ts else None,
            "last_frame_age_s": round(now - frame_ts, 1) if frame_ts else None,
            "resolution": f"{size[0]}x{size[1]}" if size else None,
            "error": self.src_error,
        }

    def timeline(self, limit: int = 100, severity: str = None, etype: str = None,
                 since: float = None) -> list:
        if self.store is None:
            return []
        return self.store.recent_events(limit=limit, severity=severity, etype=etype, since=since)

    def evidence_items(self, category: str = None, limit: int = 200) -> list:
        """Files on disk are the truth; the DB index adds detection metadata."""
        files = list_evidence(paths.EVIDENCE_DIR)
        if category:
            files = [f for f in files if f["category"] == category]
        indexed = {}
        if self.store is not None:
            for row in self.store.recent_evidence(limit=2000, category=category):
                indexed[os.path.basename(row["path"])] = row
        out = []
        for f in files[:max(1, int(limit))]:
            meta = indexed.get(f["name"], {})
            out.append({**f, "url": "/evidence/" + f["rel"],
                        "kind": meta.get("kind"), "confidence": meta.get("confidence"),
                        "timestamp": meta.get("ts")})
        return out

    def evidence_summary(self) -> dict:
        files = list_evidence(paths.EVIDENCE_DIR)
        by_cat = collections.Counter(f["category"] or "legacy" for f in files)
        total = sum(f["size"] for f in files)
        ev = self.cfg.get("evidence", {}) or {}
        return {"count": len(files), "bytes": total, "by_category": dict(by_cat),
                "retention_days": int(ev.get("retention_days", 30)),
                "max_total_mb": int(ev.get("max_total_mb", 2048)),
                "save_human": bool(ev.get("save_human", True)),
                "dir": paths.EVIDENCE_DIR,
                "recording": self.recorder.enabled,
                "db_available": bool(self.store and self.store.available),
                "db_error": getattr(self.store, "error", "") if self.store else ""}

    def diagnostics(self, timeout: float = 2.5) -> dict:
        out = devices.diagnostics(self.cfg, timeout=timeout)
        out["sonar_readings"] = self.sonar_status()
        return out

    def discover_devices(self) -> list:
        return devices.discover(self.cfg)

    def recent_firearm_detections(self, limit: int = 20) -> list:
        if self.store is None:
            return []
        return self.store.recent_events(limit=limit, etype="firearm")

    def rotation(self) -> int:
        return int(self.cfg.get("rotation", 0)) % 360

    def set_rotation(self, value: int):
        value = int(value) % 360
        self.cfg["rotation"] = value
        self.save_cfg()
        self.event("system", f"Video rotation set to {value}°")

    def rotate(self):
        """One button: rotate the video another 90° clockwise."""
        self.set_rotation(self.rotation() + 90)
        return self.rotation()

    # ------------------------------------------------------------------ threat state machine
    # DETECTION state (`_threat_state`) is what the pipeline measured on the
    # newest frames. NOTIFICATION state (`_alert_level`) is what the dashboard
    # shows and the buzzer plays. They are deliberately different objects: the
    # former must be fast, the latter must be stable, and conflating the two is
    # what let a single noisy pose pass latch the siren on for good.
    def reset_threat(self, force: bool = True):
        """Drop the detection verdicts and, by default, the alert with them.

        Used when the evidence itself goes away (stream stopped, gun detection
        switched off, sensitivity changed): an alarm must not outlive the frames
        that raised it, so this clears the notification immediately instead of
        running it down through the anti-chatter rules.
        """
        with self._lock:
            self._threat_state, self._threat_note, self._threat_since = "none", "", None
            self._aim_streak = self._gun_streak = 0
            self._aim_armed_until = self._gun_armed_until = self._pass_done_t = 0.0
            self._flag_boxes, self._flags_t = [], 0.0
            self._last_sig, self._sig_best = None, 0.0
        self._settle_alert(force=force)

    def _set_threat(self, level: str, note: str):
        """Record a DETECTION verdict; the alert gate picks it up from here."""
        with self._lock:
            changed = level != self._threat_state
            self._threat_state, self._threat_note = level, note
            self._threat_since = (now_str() if level != "none" else None) if changed else self._threat_since
        if changed:
            if level == "gun":
                self.event("gun", "ARMED: possible weapon aimed at the camera (heuristic verdict)")
            elif level == "aim":
                self.event("warn", NOTE_AIM)
            elif level == "none":
                self.event("clear", "Threat evidence lost")
            self._settle_alert()

    # ------------------------------------------------------------------ alert (notification) gate
    def _settle_alert(self, now: float = None, force: bool = False):
        """Reconcile the alert with the current detection verdict.

        Runs on a tick, not only on a transition: a verdict that decays without
        ever being re-measured (person walked off, pose model died, camera lost)
        still has to be able to clear the alarm. Going up is immediate because
        the detection level was already confirmed over several pose passes;
        going down needs the lower verdict to hold for ALERT_DOWN_S, otherwise
        one dropped pass cuts the klaxon off and re-arms it 300 ms later, which
        is exactly the stutter the operator hears as "random buzzing".
        """
        now = time.monotonic() if now is None else now
        with self._lock:
            want, note = self._threat_state, self._threat_note
            cur = self._alert_level
            if want == cur:
                if note and note != self._alert_note:
                    self._alert_note = note
                self._alert_down_t = None
                return
            if _rank(want) > _rank(cur):
                pass                                  # escalate at once
            elif not force:
                if self._alert_down_t is None:
                    self._alert_down_t = now            # calm has only just started
                    return
                if (now - self._alert_down_t < ALERT_DOWN_S
                        or now - self._alert_changed_t < ALERT_MIN_ON_S):
                    return                              # not settled yet: keep the alert as it was
            self._alert_level, self._alert_note = want, note or self._alert_note
            self._alert_since = now_str() if want != "none" else None
            self._alert_changed_t, self._alert_down_t = now, None
            self._ack_level = "none"        # a new alert always needs its own acknowledgement
            published = self._alert_locked()
        if published["level"] == "gun":
            # the frame that triggered it is encoded later in this pass; queue it there
            self._capture_pending = {"message": published["message"], "time": now_str(),
                                     "sensitivity": self._tune["sensitivity"],
                                     "signature": self._last_sig or {},
                                     "source": f"{self.src_type} {self.src_value}".strip(),
                                     "persons": self.persons,
                                     "category": "firearm_detections"}
        self.alerts.publish(dict(published, type="threat", time=now_str()))

    def _alert_locked(self) -> dict:
        """Alert state. Caller holds self._lock."""
        acked = (self._alert_level != "none" and self._ack_level == self._alert_level)
        return {"level": self._alert_level, "active": self._alert_level != "none",
                "message": self._alert_note or {"gun": NOTE_GUN, "aim": NOTE_AIM}.get(
                    self._alert_level, ""),
                "since": self._alert_since, "acknowledged": acked,
                "siren": self._alert_level == "gun" and not acked}

    def alert_snapshot(self) -> dict:
        with self._lock:
            return self._alert_locked()

    def acknowledge_alert(self) -> dict:
        """Operator has seen the current alert: silence it until the level changes.

        The detection itself is untouched (the video border and threat panel keep
        showing it); only the notification sound/box is acknowledged.
        """
        with self._lock:
            level = self._alert_level
            self._ack_level = level
            snap = self._alert_locked()
        if level != "none":
            self.event("system", f"Operator acknowledged alert ({level})", source="OPERATOR")
            self.alerts.publish({"type": "threat", **snap, "time": now_str()})
        return snap

    def _threat_watchdog(self, now: float):
        """Expire a verdict whose evidence stopped being refreshed.

        Pose inference can stop producing verdicts without the loop noticing:
        the model is still loading, an inference throws, or the camera stalled.
        Each of those used to leave the armed state exactly as it was, forever.
        """
        with self._lock:
            level = self._threat_state
            if level == "none":
                return
            stalled = now - self._pass_done_t > RESULT_STALE_S
            gun_dead = now >= self._gun_armed_until
            aim_dead = now >= self._aim_armed_until
        if stalled:
            self._flag_boxes, self._flags_t = [], 0.0
            self._last_sig, self._sig_best = None, 0.0
            self._set_threat("none", "")
            self._settle_alert(now, force=True)      # a stalled camera is not a threat
        elif level == "gun" and gun_dead:
            self._set_threat("aim" if not aim_dead else "none", NOTE_AIM if not aim_dead else "")
        elif level == "aim" and aim_dead:
            self._set_threat("none", "")

    def _last_evidence_url(self) -> str:
        jpg = (self.recorder.last or {}).get("jpg")
        if not jpg:
            return ""
        try:
            rel = os.path.relpath(jpg, paths.EVIDENCE_DIR).replace(os.sep, "/")
        except ValueError:
            return ""
        return "/evidence/" + rel

    def _telemetry(self) -> dict:
        """CPU/GPU load for the AI engine card (optional, cached)."""
        now = time.time()
        cached = getattr(self, "_tel", None)
        if cached and now - getattr(self, "_tel_at", 0.0) < 3.0:
            return cached
        cpu = None
        try:
            import psutil
            cpu = round(float(psutil.cpu_percent(interval=None)), 1)
        except Exception:  # noqa - psutil is optional
            cpu = None
        gpu = "CPU only"
        try:
            import torch
            if torch.cuda.is_available():
                gpu = torch.cuda.get_device_name(0)
        except Exception:  # noqa
            pass
        self._tel = {"cpu_percent": cpu, "gpu": gpu,
                     "pose_ms": round(self._pose_ms, 1),
                     "firearm_ms": round(getattr(self.firearm, "inference_ms", 0.0), 1)
                     if self.firearm else 0.0}
        self._tel_at = now
        return self._tel

    def _evidence_saved(self, saved: dict):
        files = [os.path.basename(p) for p in saved.values() if p]
        self.event("system", "Evidence written to evidence/: " + (", ".join(files) or "nothing"))
        self.alerts.publish({"type": "evidence", "files": files, "time": now_str()})

    # ------------------------------------------------------- threat worker thread
    def _post_threat(self, frame, dets, fgen):
        """Hand the newest analysed frame to the threat worker (never blocks)."""
        if not self.cfg.get("gun_detect", True):
            return
        with self._threat_cv:
            self._threat_in = (frame, dets, fgen)
            self._threat_seq += 1
            self._threat_cv.notify()

    def _threat_loop(self):
        """Pose + gun signature, off the video path.

        Pose inference is 60-200 ms on a CPU; running it inside the frame loop
        froze the picture for that long every time it fired. Here it only ever
        reads the newest frame, so the dashboard keeps its own frame rate and
        the alarm still reacts within a pass.
        """
        seen = 0
        while not self._shutdown.is_set():
            with self._threat_cv:
                self._threat_cv.wait_for(
                    lambda: self._threat_seq != seen or self._shutdown.is_set(), 0.25)
                if self._shutdown.is_set():
                    return
                seen, item = self._threat_seq, self._threat_in
            # Tick first, every time: verdicts have to expire even when no new
            # frame arrives, the pose model is down, or the throttle skips the
            # pass. This is the only thing that guarantees an alarm can end.
            tick = time.monotonic()
            self._threat_watchdog(tick)
            self._settle_alert(tick)
            if item is None:
                continue
            frame, dets, fgen = item
            if fgen != self._gen or not self.running:
                continue
            if not self.cfg.get("gun_detect", True):
                self._flag_boxes = []
                self.reset_threat()
                continue
            now = time.monotonic()
            hot = bool(self._threat_state != "none" or self._aim_streak or self._gun_streak)
            if now - self._last_pose_t < (POSE_INTERVAL_FAST if hot else POSE_INTERVAL):
                continue
            self._last_pose_t = now
            if not dets:
                self._flag_boxes, self._flags_t = [], 0.0
                self._bump(False, False)
                continue
            try:
                self._threat_pass(frame, dets)
            except Exception:
                log.exception("threat pass failed")

    def _threat_pass(self, frame, dets):
        """Pose pass: find arms aimed into the lens, then check the wrist region."""
        if not self.det.pose_ready:
            self.det.ensure_pose()
            return
        h, w = frame.shape[:2]
        t0 = time.perf_counter()
        pose_people = self.det.pose_detect(frame, conf=0.30, boxes=dets)
        self._pose_ms = (time.perf_counter() - t0) * 1000.0

        flags, any_aim, any_gun, best_sig, best_info = {}, False, False, 0.0, None
        for (px1, py1, px2, py2, _pc, kps, kconf) in pose_people:
            cands = aim_candidates(kps, kconf, py2 - py1, w, h, self._tune)
            if not cands:
                continue
            any_aim = True
            level = "aim"
            for c in cands:
                score, info = gun_signature(frame, c["wrist"], c["elbow"], c["head"],
                                            self._tune, c.get("chest"))
                if score > best_sig:
                    best_sig, best_info = score, dict(info, arm=round(float(c["short"]), 2),
                                                      aim_deg=round(float(c["err_deg"]), 1),
                                                      head=round(float(c["head"]), 1))
                if score >= self._tune["gun_min"]:
                    level, any_gun = "gun", True
            flags[(px1, py1, px2, py2)] = "gun" if flags.get((px1, py1, px2, py2)) == "gun" else level
        # A reading belongs to the frame that produced it. Keeping the last one
        # alive made the dashboard meter sit at "armed" long after the evidence
        # was gone, so the operator could see a threat the camera no longer had.
        self._last_sig, self._sig_best = (best_info, best_sig) if best_info is not None else (None, 0.0)
        if any_gun and best_info is not None:
            log.info("gun signature %.2f (min %.2f) %s", best_sig, self._tune["gun_min"], best_info)
        self._flag_boxes, self._flags_t = list(flags.items()), time.monotonic()
        self._bump(any_aim, any_gun)

    def _bump(self, any_aim: bool, any_gun: bool):
        """Detection-level hysteresis: confirm over passes, then hold by the clock.

        Streaks alone could not decide when to stand down - a counter that is
        only ever decremented while a new verdict arrives keeps its value for as
        long as no verdict arrives at all, which is precisely the moment an alarm
        should end. So a confirmed verdict also gets a deadline, refreshed only
        by fresh confirmations: fast to arm once the proof is there, and
        guaranteed to expire when the proof stops arriving.
        """
        now = time.monotonic()
        self._pass_done_t = now
        self._gun_streak = self._gun_streak + 1 if any_gun else max(0, self._gun_streak - 1)
        self._aim_streak = self._aim_streak + 1 if any_aim else max(0, self._aim_streak - 1)
        # A hold may only sustain a verdict that is already confirmed. Renewing
        # it on the first hit would make confirm_passes meaningless and the
        # alarm would fire on any single noisy blob.
        if self._gun_streak >= self._tune["confirm_passes"]:
            self._gun_armed_until = now + GUN_HOLD_S
        if self._aim_streak >= self._tune["warn_passes"]:
            self._aim_armed_until = now + AIM_HOLD_S
        if now < self._gun_armed_until:
            self._set_threat("gun", NOTE_GUN)
        elif now < self._aim_armed_until:
            self._set_threat("aim", NOTE_AIM)
        else:
            self._set_threat("none", "")

    def _flags_for(self, dets):
        """Tag the current person boxes with the newest pose verdicts (by IoU).

        Matching by overlap instead of by list index matters: the person
        detector re-orders boxes between frames, and an index that survived a
        pose pass could paint an innocent bystander red. The verdicts carry an
        age for the same reason - pose runs several times slower than the video,
        so an unexpired flag draws last week's threat on tonight's frame.
        """
        out = {}
        boxes = self._flag_boxes
        if not boxes or time.monotonic() - self._flags_t > FLAG_TTL_S:
            return out
        for i, d in enumerate(dets):
            best, best_v = None, 0.0
            for (box, level) in boxes:
                v = _iou(box, d[:4])
                if v > best_v:
                    best, best_v = level, v
            if best is not None and best_v > 0.25:
                out[i] = best
        return out

    # ------------------------------------------------------------------ source control
    @property
    def mode(self) -> str:
        if self.src_type == "file":
            return "PLAYBACK / DEMO"
        if self.src_type in ("webcam", "stream"):
            return "LIVE"
        return "NO SOURCE"

    def resolve_auto(self):
        """First-launch priority: webcam -> bundled sample -> source chooser. Not persisted."""
        if self._probe_webcam(0):
            self.auto_note = "Auto-selected laptop webcam"
            return "webcam", "0"
        sample = find_sample()
        if sample:
            self.auto_note = "No webcam found – showing bundled sample clip (PLAYBACK / DEMO)"
            return "file", sample
        self.auto_note = "No webcam and no sample clip: select a source"
        return "none", ""

    def _probe_webcam(self, idx: int) -> bool:
        cap = None
        try:
            cap = self._open_webcam(idx)
            if not cap.isOpened():
                return False
            ok, fr = cap.read()
            return bool(ok and fr is not None)
        except Exception:
            return False
        finally:
            if cap is not None:
                cap.release()

    @staticmethod
    def _open_webcam(idx: int):
        if os.name == "nt":
            return cv2.VideoCapture(int(idx), cv2.CAP_DSHOW)
        return cv2.VideoCapture(int(idx))

    def scan_cameras(self, limit: int = 4):
        # Probing a camera that is already streaming opens a second handle and
        # can freeze both the preview and the scan itself. While a webcam is
        # live, the only truthful answer is the camera in use.
        if self.running and self.src_type == "webcam":
            return [{"index": int(self.src_value), "name": f"Camera {self.src_value} (in use)"}]
        found = []
        for i in range(limit):
            if self._probe_webcam(i):
                found.append({"index": i, "name": f"Camera {i}"})
        return found

    def set_source(self, stype: str, value: str = "", persist: bool = True, start: bool = True):
        if stype == "stream":
            value = cfgmod.normalize_stream_url(value)
            self.cfg["last_pi_url"] = value
        elif stype == "file":
            if not value or not os.path.isfile(value):
                raise ValueError("Video file not found. Use Browse to pick an MP4 file.")
        elif stype == "webcam":
            value = str(int(value or 0))
        elif stype != "none":
            raise ValueError("Unknown source type")
        self.stop()
        with self._lock:
            self.src_type, self.src_value = stype, value
            self.src_error, self.src_info = "", ""
            self.src_state = "stopped"
            self.auto_note = ""
        if persist:
            self.cfg["source"] = {"type": stype, "value": value}
            self.save_cfg()
        self.event("system", f"Source selected: {stype} {value if stype != 'webcam' else 'camera ' + value}")
        if start and stype != "none":
            self.start()

    def start(self):
        with self._lock:
            if self.src_type == "none":
                raise ValueError("No source selected.")
            if self.running:
                return
            self.running = True
            self._gen += 1
            gen = self._gen
            self._stop_evt = threading.Event()
            self.src_state, self.src_error = "connecting", ""
            self._reader = threading.Thread(target=self._reader_loop, args=(gen, self._stop_evt),
                                            name=f"reader-{gen}", daemon=True)
            self._reader.start()
        self.event("system", "Stream started")

    def stop(self, join: bool = True):
        with self._lock:
            was = self.running
            self.running = False
            self._gen += 1
            self._stop_evt.set()
            t = self._reader
            conn = self._active_conn
        self.reset_threat()               # an alarm must not outlive the stream that raised it
        if conn is not None:
            try:
                conn.close()           # unblocks a pending network read
            except Exception:
                pass
        if join and t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=8)
        with self._lock:
            self.src_state = "stopped"
            self._reader = None
        self._clear_display()
        if was:
            self.event("system", "Stream stopped")

    def reconnect(self):
        if self.src_type == "none":
            raise ValueError("No source selected.")
        self.event("system", "Manual reconnect requested")
        self.stop()
        self.start()

    def _clear_display(self):
        with self._raw_cv:
            self._raw = None
        with self._lock:
            self.persons, self.max_conf = 0, 0.0
            self._last_count = 0
            self._raw_times.clear()
        with self._jpeg_cv:
            self._jpeg = None
            self._jpeg_seq += 1
            self._jpeg_cv.notify_all()

    # ------------------------------------------------------------------ reader thread
    def _publish_raw(self, frame, gen):
        with self._raw_cv:
            self._raw = (frame, gen)
            self._raw_seq += 1
            self._raw_cv.notify_all()
        with self._lock:
            self._raw_times.append(time.monotonic())

    def _reader_loop(self, gen, stop_evt):
        delay, first = 1.0, True
        stype, value = self.src_type, self.src_value
        while not stop_evt.is_set() and gen == self._gen:
            try:
                self._run_source(stype, value, gen, stop_evt)
                if stype == "file":
                    break                   # file ended or failed: do not loop forever
                raise RuntimeError("Source closed")
            except Exception as e:  # noqa
                if stop_evt.is_set():
                    break
                msg = str(e)
                log.warning("source error (%s): %s", stype, msg)
                was_connected = self.src_state == "connected"
                with self._lock:
                    self.src_error = msg
                    self.src_state = "reconnecting" if self.cfg.get("auto_reconnect", True) else "error"
                if first or was_connected:
                    self.event("error", ("Source lost: " if was_connected else "Cannot connect: ") + msg)
                first = False
                if was_connected:
                    delay = 1.0
                if stype == "file" or not self.cfg.get("auto_reconnect", True):
                    with self._lock:
                        self.src_state = "error"
                    break
                with self._lock:
                    self.src_info = f"Retrying in {delay:.0f}s"
                if stop_evt.wait(delay):
                    break
                delay = min(delay * 2, 10.0)
        if gen == self._gen:
            with self._lock:
                if self.src_state in ("error", "ended"):
                    self.running = False

    def _mark_connected(self, info=""):
        with self._lock:
            was = self.src_state
            self.src_state, self.src_error, self.src_info = "connected", "", info
        if was != "connected":
            self.event("connect", f"Source connected {info}".strip())

    def _run_source(self, stype, value, gen, stop_evt):
        if stype == "stream":
            self._run_stream(value, gen, stop_evt)
        elif stype == "webcam":
            self._run_webcam(value, gen, stop_evt)
        elif stype == "file":
            self._run_file(value, gen, stop_evt)
        else:
            raise RuntimeError("no source")

    def _alive(self, gen, stop_evt):
        return gen == self._gen and not stop_evt.is_set()

    def _run_stream(self, url, gen, stop_evt):
        rd = MjpegReader(url, timeout=5.0)
        with self._lock:
            if self.src_state != "reconnecting":
                self.src_state = "connecting"
        rd.open()
        self._active_conn = rd._conn
        try:
            while self._alive(gen, stop_evt):
                frame = rd.read_frame()
                self._mark_connected(url)
                self._publish_raw(frame, gen)
        finally:
            self._active_conn = None
            rd.close()

    def _run_webcam(self, idx, gen, stop_evt):
        cap = self._open_webcam(int(idx))
        try:
            if not cap.isOpened():
                raise RuntimeError(f"Cannot open camera {idx} (in use, blocked by Windows privacy settings, or unplugged)")
            fails = 0
            while self._alive(gen, stop_evt):
                ok, frame = cap.read()
                if not ok or frame is None:
                    fails += 1
                    if fails > 20:
                        raise RuntimeError("Camera stopped delivering frames")
                    time.sleep(0.05)
                    continue
                fails = 0
                self._mark_connected(f"camera {idx}")
                self._publish_raw(frame, gen)
        finally:
            cap.release()

    def _run_file(self, path, gen, stop_evt):
        cap = cv2.VideoCapture(path)
        try:
            if not cap.isOpened():
                raise RuntimeError(f"Cannot open video file: {os.path.basename(path)}")
            fps = cap.get(cv2.CAP_PROP_FPS)
            fps = fps if fps and 1 < fps < 120 else 30.0
            period = 1.0 / fps
            self._mark_connected(os.path.basename(path))
            nxt = time.monotonic()
            while self._alive(gen, stop_evt):
                ok, frame = cap.read()
                if not ok or frame is None:
                    if self.cfg.get("loop_video", True) and cap.get(cv2.CAP_PROP_POS_FRAMES) > 0:
                        cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                        continue
                    with self._lock:
                        self.src_state, self.src_info = "ended", "Playback finished"
                    self.event("system", "Playback finished")
                    return
                self._publish_raw(frame, gen)
                nxt += period
                wait = nxt - time.monotonic()
                if wait > 0:
                    stop_evt.wait(wait)
                else:
                    nxt = time.monotonic()
        finally:
            cap.release()

    # ------------------------------------------------------------------ inference thread
    def _infer_loop(self):
        last_seq = 0
        while not self._shutdown.is_set():
            with self._raw_cv:
                if not self._raw_cv.wait_for(lambda: self._raw_seq != last_seq or self._shutdown.is_set(), 0.5):
                    continue
                item, last_seq = self._raw, self._raw_seq
            if item is None or self._shutdown.is_set():
                continue
            frame, fgen = item
            if fgen != self._gen or not self.running:
                continue                      # stale frame from a stopped/replaced source
            try:
                self._process(frame, fgen)
            except Exception:
                if not self._infer_err_logged:
                    log.exception("frame processing error")
                    self._infer_err_logged = True
                    self.event("error", "Frame processing error (see logs/aurora.log)")
                time.sleep(0.1)

    def _rotate(self, frame):
        rot = self.rotation()
        if rot in ROT_CODES:
            frame = cv2.rotate(frame, ROT_CODES[rot])
        return frame

    def _process(self, frame, fgen):
        frame = self._rotate(frame)           # rotation happens BEFORE detection
        h, w = frame.shape[:2]
        # 1024 px wide is plenty for the dashboard and costs ~40% less per
        # frame than 1280 for draw, encode and delivery - the difference between
        # a smooth feed and a slideshow on a laptop CPU also running the model.
        if w > MAX_FRAME_W:
            s = MAX_FRAME_W / w
            frame = cv2.resize(frame, (MAX_FRAME_W, int(h * s)))
            h, w = frame.shape[:2]
        self.last_frame_epoch = time.time()
        self.frame_size = (w, h)
        annotated = bool(self.cfg.get("overlay", True))
        dets, t_ms, active = [], 0.0, False
        if self.cfg.get("detect_enabled", True) and self.det.ready:
            t0 = time.perf_counter()
            dets = self.det.detect(frame, float(self.cfg.get("confidence", 0.35)))
            t_ms = (time.perf_counter() - t0) * 1000
            active = True
            self._times.append(time.perf_counter())
            # Hand the frame to the threat worker: pose inference never blocks
            # the video, so the feed no longer hitches whenever it fires.
            self._post_threat(frame, dets, fgen)
        else:
            if self._threat_state != "none":
                self.reset_threat()
        flags = self._flags_for(dets)
        with self._lock:
            # The boxes follow the ALERT, not the raw per-pass verdict, so the
            # picture and the notification can never disagree: when the alert
            # clears, every person is green again on this very frame.
            alert = self._alert_level
        threat_all = alert == "gun"

        # Dedicated firearm model (only when trained weights are supplied).
        # It runs every third processed frame: a slower cadence than the person
        # model, so a CPU-only laptop still keeps a watchable feed.
        firearm_hits = []
        if (self.firearm is not None and bool(self.cfg.get("firearm", {}).get("enabled"))
                and self.firearm.ready):
            self._firearm_tick += 1
            if self._firearm_tick % 3 == 1:
                try:
                    firearm_hits = self.firearm.detect(frame)
                except Exception:
                    log.exception("firearm detection failed")
                    firearm_hits = []
                for hit in firearm_hits:
                    self.event("firearm",
                               f"POTENTIAL FIREARM DETECTION: {hit['label']} "
                               f"({hit['confidence']:.2f}) - REQUIRES OPERATOR VERIFICATION",
                               source="AI", confidence=hit["confidence"], severity="detection")
                if firearm_hits:
                    self._request_capture("firearm_detections", {
                        "message": "Firearm model detection",
                        "detections": firearm_hits, "source": self.camera_status()["stream_url"]},
                        cooldown=0.0)

        out = frame.copy() if annotated else frame
        if annotated:
            for i, (x1, y1, x2, y2, c) in enumerate(dets):
                lvl = flags.get(i, "person")
                if lvl == "gun" or threat_all:
                    col, tag = RED, "ARMED"
                elif lvl == "aim" or alert == "aim":
                    col, tag = AMBER, "POINTING"
                else:
                    col, tag = GREEN, "person"
                p1, p2 = (int(x1), int(y1)), (int(x2), int(y2))
                cv2.rectangle(out, p1, p2, col, 2)
                label = f"{tag} {c:.2f}"
                (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.55, 1)
                ty = max(p1[1], th + 8)
                cv2.rectangle(out, (p1[0], ty - th - 8), (p1[0] + tw + 8, ty), col, -1)
                cv2.putText(out, label, (p1[0] + 4, ty - 5), cv2.FONT_HERSHEY_SIMPLEX, 0.55,
                            (20, 20, 20), 1, cv2.LINE_AA)
            for hit in firearm_hits:
                x1, y1, x2, y2 = (int(v) for v in hit["box"])
                cv2.rectangle(out, (x1, y1), (x2, y2), RED, 2)
                label = f"POTENTIAL FIREARM {hit['confidence']:.2f}"
                (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.52, 1)
                ty = max(y1, th + 8)
                cv2.rectangle(out, (x1, ty - th - 8), (x1 + tw + 8, ty), RED, -1)
                cv2.putText(out, label, (x1 + 4, ty - 5), cv2.FONT_HERSHEY_SIMPLEX, 0.52,
                            (255, 255, 255), 1, cv2.LINE_AA)
        # No warning text is burned into the picture: an alert is a notification
        # in the side column, and the feed stays watchable. The live signature
        # reading is in the same panel via /api/status.
        if annotated and self.mode.startswith("PLAYBACK"):
            cv2.putText(out, "PLAYBACK / DEMO", (14, h - 18), cv2.FONT_HERSHEY_SIMPLEX, 0.8, AMBER, 2, cv2.LINE_AA)
        if annotated and self.cfg.get("demo_mode"):
            cv2.putText(out, "DEMO MODE - SIMULATED SENSOR DATA", (14, 26), cv2.FONT_HERSHEY_SIMPLEX,
                        0.55, AMBER, 2, cv2.LINE_AA)
        n = len(dets)
        if fgen != self._gen or not self.running:
            return
        with self._lock:
            self.persons = n if active else 0
            self.max_conf = max((d[4] for d in dets), default=0.0)
            if active:
                self.infer_ms = t_ms
                ts = self._times
                if len(ts) >= 2 and ts[-1] > ts[0]:
                    self.infer_fps = (len(ts) - 1) / (ts[-1] - ts[0])
                self.frames_processed += 1
            if n > 0:
                self.last_detection = now_str()
                self.last_detection_ts = time.time()
        if active:
            self._count_events(n)
        if n > 0 and self.recorder.enabled and bool(self.cfg.get("evidence", {}).get("save_human", True)):
            cooldown = float(self.cfg.get("evidence", {}).get("human_cooldown_s", 20.0))
            if time.time() - self._human_capture_at >= cooldown:
                self._human_capture_at = time.time()
                self._request_capture("human_detections", {
                    "message": "HUMAN DETECTED", "persons": n,
                    "confidence": round(float(self.max_conf), 3),
                    "source": self.camera_status()["stream_url"]})
        q = int(self.cfg.get("jpeg_quality", 80))
        ok, buf = cv2.imencode(".jpg", out, [cv2.IMWRITE_JPEG_QUALITY, q])
        if ok:
            jpg = buf.tobytes()
            with self._jpeg_cv:
                self._jpeg = jpg
                self._jpeg_seq += 1
                self._jpeg_cv.notify_all()
            self.recorder.offer(jpg)
        if self._capture_pending:
            meta, self._capture_pending = self._capture_pending, None
            self.recorder.capture(meta, on_done=self._evidence_saved,
                                  category=meta.get("category", "firearm_detections"))
        if self._capture_queue:
            category, meta, cooldown = self._capture_queue.popleft()
            self.recorder.capture(meta, on_done=self._evidence_saved, category=category,
                                  cooldown=cooldown)

    def _count_events(self, n):
        t = time.time()
        if n != self._last_count and t - self._last_ev_time >= 1.0:
            if n > 0 and self._last_count == 0:
                self.event("detect", f"Person detected – {n} visible (best {self.max_conf:.2f})")
            elif n == 0:
                self.event("clear", "No persons visible")
            else:
                self.event("detect", f"Person count changed {self._last_count} → {n}")
            self._last_count, self._last_ev_time = n, t

    # ------------------------------------------------------------------ outputs
    def wait_jpeg(self, last_seq: int, timeout: float = 1.0):
        with self._jpeg_cv:
            self._jpeg_cv.wait_for(lambda: self._jpeg_seq != last_seq or self._shutdown.is_set(), timeout)
            return self._jpeg, self._jpeg_seq

    def snapshot_jpeg(self):
        return self._jpeg

    def status(self) -> dict:
        # Device snapshots are taken before the engine lock: resolving a mDNS
        # camera name can block, and the status poll must never wait on DNS.
        camera = self.camera_status()
        sonar = self.sonar_status()
        firearm = self.firearm_status()
        telemetry = self._telemetry()
        with self._lock:
            alert = self._alert_locked()
            # `threat` = raw detection; `alert` = what the dashboard shows and
            # the buzzer plays. Exposing both keeps the UI honest about how far
            # behind the current frame a displayed alert actually is.
            detection = {"level": self._threat_state, "message": self._threat_note,
                         "since": self._threat_since,
                         "age_s": round(max(0.0, time.monotonic() - self._pass_done_t), 2)
                         if self._pass_done_t else None}
            fresh = time.monotonic() - self._flags_t <= FLAG_TTL_S
            return {
                "app": "AURORA",
                "brand": {"organisation": "TRINETRA FOUNDATION", "system": "AURORA",
                          "tagline": "AUTONOMOUS SURVEILLANCE & MONITORING SYSTEM"},
                "mode": self.mode,
                "running": self.running,
                "source": {"type": self.src_type, "value": self.src_value, "state": self.src_state,
                           "error": self.src_error, "info": self.src_info},
                "auto_note": self.auto_note,
                "model": {"state": self.det.state, "message": self.det.message,
                          "progress": round(self.det.progress, 3),
                          "device": getattr(self.det, "device", "cpu")},
                "pose": {"state": self.det.pose_state, "message": self.det.pose_message},
                "gun_detect": bool(self.cfg.get("gun_detect", True)),
                "gun_sensitivity": float(self.cfg.get("gun_sensitivity", DEFAULT_SENSITIVITY)),
                "tune": {"gun_min": round(self._tune["gun_min"], 3),
                         "aim_max_deg": round(self._tune["aim_max_deg"], 1),
                         "confirm_passes": self._tune["confirm_passes"],
                         "warn_passes": self._tune["warn_passes"]},
                "signature": self._last_sig if fresh else None,
                "evidence": {"enabled": self.recorder.enabled, "dir": paths.EVIDENCE_DIR,
                             "count": self.recorder.count,
                             "last": self.recorder.last["base"] if self.recorder.last else None,
                             "last_url": self._last_evidence_url(),
                             "last_category": (self.recorder.last or {}).get("category"),
                             "clip_ready": bool(self.recorder.last and not self.recorder.last.get("clip_pending")),
                             "busy": self.recorder.busy},
                "system": telemetry,
                "threat": detection,
                "alert": alert,
                "weapon_model": "none: YOLO11n has no firearm class (COCO 80); verdict is "
                                "aim-geometry + wrist-signature heuristics",
                "rotation": self.rotation(),
                "detect_enabled": bool(self.cfg.get("detect_enabled", True)),
                "ai_active": bool(self.det.ready and self.cfg.get("detect_enabled", True)
                                  and self.src_state == "connected"),
                "persons": self.persons,
                "best_confidence": round(self.max_conf, 3),
                "fps": round(self.infer_fps, 1) if self.src_state == "connected" else 0.0,
                "inference_ms": round(self.infer_ms, 1),
                "pose_ms": round(self._pose_ms, 1),
                "frames_processed": self.frames_processed,
                "confidence": float(self.cfg.get("confidence", 0.35)),
                "last_detection": self.last_detection,
                "last_pi_url": self.cfg.get("last_pi_url", ""),
                "server_time": now_str(),
                "has_sample": find_sample() is not None,
                "overlay": bool(self.cfg.get("overlay", True)),
                "demo_mode": bool(self.cfg.get("demo_mode", False)),
                "camera": camera,
                "sonar": sonar,
                "firearm": firearm,
                "devices_online": int(bool(camera.get("online"))) + int(sonar.get("status") == "ONLINE")
                                  + int(bool(self.det.ready)),
                "evidence_pending": len(self._capture_queue),
                "store": {"available": bool(self.store and self.store.available),
                          "error": getattr(self.store, "error", "") if self.store else "not configured"},
            }

    def shutdown(self):
        self._shutdown.set()
        self.stop(join=True)
        self.recorder.wait()
        with self._raw_cv:
            self._raw_cv.notify_all()
        with self._jpeg_cv:
            self._jpeg_cv.notify_all()
        with self._threat_cv:
            self._threat_cv.notify_all()
        if self.sonar is not None:
            self.sonar.stop()
        if self.firearm is not None:
            self.firearm.shutdown()
        if self.store is not None:
            self.store.close()
        for th in (self._infer_thread, self._threat_thread):
            if th.is_alive():
                th.join(timeout=5)   # a mid-inference pass would otherwise outlive teardown
