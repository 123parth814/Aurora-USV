"""YOLO11n person detector + pose-based gun threat analysis.

Model loading/downloading runs in background threads. Beside the person
detector (yolo11n.pt) this module can lazily fetch and run yolo11n-pose.pt,
whose body keypoints power the "person aiming a gun at the camera" logic.

Two stages, both driven by one 0..1 sensitivity value (see tuning()):

  1. AIM CANDIDATE - an arm is pointed *into* the lens. In a 2D image that
     reads as a foreshortened arm (shoulder -> wrist much shorter than the
     person's real reach) whose direction still lands on the principal point
     of the frame, with the elbow on the line. Direction, not length, is the
     cue: a raised empty hand beside the head is neither.
  2. GUN SIGNATURE - the wrist region is unwrapped into a corridor aligned
     with that arm axis and checked for a rigid barrel: a dark, elongated
     blob that starts AT the hand, is aligned with the axis, is a
     plausible gun size next to the head, differs from the background it
     sits on, and is not skin. Background shadow, hair or an empty hand
     fail at least one of those, which is what keeps bare hands from
     arming the alarm.
"""
import logging
import math
import os
import threading
import time
import urllib.request

import cv2
import numpy as np

from . import paths

log = logging.getLogger("aurora.detector")

MODEL_URL = "https://github.com/ultralytics/assets/releases/download/v8.3.0/yolo11n.pt"
POSE_URL = "https://github.com/ultralytics/assets/releases/download/v8.3.0/yolo11n-pose.pt"
MIN_MODEL_BYTES = 4_000_000
DOWNLOAD_ATTEMPTS = 3
MAX_POSE_PEOPLE = 2      # largest two people only: the shooter is one of them
POSE_CROP_PAD = 0.14     # context around the person box, as a fraction of its size
ANCHOR_BACK = 0.35       # corridor starts this far behind the wrist (head units)

# COCO pose keypoint indices
L_SHOULDER, R_SHOULDER = 5, 6
L_ELBOW, R_ELBOW = 7, 8
L_WRIST, R_WRIST = 9, 10
L_HIP, R_HIP = 11, 12


def _best_device() -> str:
    """CUDA when the installed PyTorch exposes it, otherwise CPU.

    The launcher installs CPU-only wheels by design (small, no NVIDIA download),
    so this normally resolves to 'cpu'; a GPU build of torch is used automatically.
    """
    try:
        import torch
        return "cuda" if torch.cuda.is_available() else "cpu"
    except Exception:  # noqa
        return "cpu"


def download_model(dest: str = None, url: str = MODEL_URL, progress=None) -> str:
    """Download weights with a bounded number of attempts. Raises RuntimeError on failure."""
    dest = dest or paths.MODEL_PATH
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    last = None
    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        try:
            tmp = dest + ".part"
            with urllib.request.urlopen(url, timeout=30) as r, open(tmp, "wb") as f:
                total = int(r.headers.get("Content-Length") or 0)
                done = 0
                while True:
                    chunk = r.read(65536)
                    if not chunk:
                        break
                    f.write(chunk)
                    done += len(chunk)
                    if progress and total:
                        progress(done / total)
            if os.path.getsize(tmp) < MIN_MODEL_BYTES:
                raise RuntimeError("downloaded file is too small (incomplete download)")
            os.replace(tmp, dest)
            return dest
        except Exception as e:  # noqa
            last = e
            log.warning("model download attempt %d/%d failed: %s", attempt, DOWNLOAD_ATTEMPTS, e)
            time.sleep(min(2 * attempt, 6))
    raise RuntimeError(
        f"Could not download YOLO11n weights after {DOWNLOAD_ATTEMPTS} attempts ({last}). "
        f"Connect to the internet once and restart Aurora, or place yolo11n.pt in: {os.path.dirname(dest)}")


class Detector:
    def __init__(self, model_path: str = None, imgsz: int = 640, pose_path: str = None):
        self.model_path = model_path or paths.MODEL_PATH
        self.pose_path = pose_path or paths.POSE_MODEL_PATH
        self.imgsz = imgsz
        self.imgsz_pose = min(imgsz, 480)          # pose runs smaller: it is throttled
        self.state = "idle"        # idle | downloading | loading | ready | error
        self.message = "Model not loaded"
        self.progress = 0.0
        self.device = "cpu"       # set to 'cuda' when the installed torch exposes a GPU
        self._model = None
        self._lock = threading.Lock()
        self._thread = None
        # pose / gun threat subsystem
        self.pose_state = "idle"   # idle | downloading | loading | ready | error
        self.pose_message = "Gun-threat model not loaded"
        self._pose_model = None
        self._pose_lock = threading.Lock()
        self._pose_run_lock = threading.Lock()
        self._pose_thread = None

    # -- person model loading -------------------------------------------
    def start_loading(self):
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            if self.state == "ready":
                return
            self._thread = threading.Thread(target=self._load, name="model-loader", daemon=True)
            self._thread.start()

    def _set(self, state, msg, progress=None):
        self.state, self.message = state, msg
        if progress is not None:
            self.progress = progress

    def _load(self):
        try:
            if not os.path.isfile(self.model_path) or os.path.getsize(self.model_path) < MIN_MODEL_BYTES:
                self._set("downloading", "Downloading YOLO11n weights (one-time)…", 0.0)
                download_model(self.model_path, progress=lambda p: setattr(self, "progress", p))
            self._set("loading", "Loading YOLO11n model…", 1.0)
            import numpy as np
            from ultralytics import YOLO
            self.device = _best_device()
            model = YOLO(self.model_path)
            model.predict(np.zeros((self.imgsz, self.imgsz, 3), np.uint8), imgsz=self.imgsz,
                          device=self.device, verbose=False)  # warm-up
            self._model = model
            self._set("ready", f"YOLO11n loaded ({self.device.upper()})", 1.0)
            log.info("model ready: %s", self.model_path)
        except Exception as e:  # noqa
            log.exception("model load failed")
            self._model = None
            self._set("error", f"Model failed: {e}")

    # -- pose / gun-threat model loading ---------------------------------
    def ensure_pose(self):
        """Start pose-model loading once (idempotent, background thread)."""
        with self._pose_lock:
            if self._pose_thread and self._pose_thread.is_alive():
                return
            if self.pose_state in ("ready", "loading", "downloading"):
                return
            self._pose_thread = threading.Thread(target=self._load_pose, name="pose-loader", daemon=True)
            self._pose_thread.start()

    def _set_pose(self, state, msg):
        self.pose_state, self.pose_message = state, msg

    def _load_pose(self):
        try:
            if not os.path.isfile(self.pose_path) or os.path.getsize(self.pose_path) < MIN_MODEL_BYTES:
                self._set_pose("downloading", "Downloading gun-threat model (one-time, 6 MB)…")
                download_model(self.pose_path, url=POSE_URL)
            self._set_pose("loading", "Loading gun-threat model…")
            import numpy as np
            from ultralytics import YOLO
            model = YOLO(self.pose_path)
            model.predict(np.zeros((self.imgsz_pose, self.imgsz_pose, 3), np.uint8),
                          imgsz=self.imgsz_pose, device=self.device, verbose=False)  # warm-up
            self._pose_model = model
            self._set_pose("ready", "Gun-threat model ready")
            log.info("pose model ready: %s", self.pose_path)
        except Exception as e:  # noqa
            log.exception("pose model load failed")
            self._pose_model = None
            self._set_pose("error", f"Gun-threat model unavailable: {e}")

    # -- inference ---------------------------------------------------------
    @property
    def ready(self) -> bool:
        return self.state == "ready" and self._model is not None

    @property
    def pose_ready(self) -> bool:
        return self.pose_state == "ready" and self._pose_model is not None

    def detect(self, frame, conf: float):
        """Return list of (x1, y1, x2, y2, confidence) for class 'person'."""
        res = self._model.predict(frame, imgsz=self.imgsz, conf=conf, classes=[0],
                                  device=self.device, verbose=False)[0]
        out = []
        for b in res.boxes:
            x1, y1, x2, y2 = (float(v) for v in b.xyxy[0].tolist())
            out.append((x1, y1, x2, y2, float(b.conf[0])))
        return out

    def pose_detect(self, frame, conf: float = 0.25, boxes=None):
        """Return (x1, y1, x2, y2, conf, kps, kconf) per person.

        kps is (17, 2) pixel xy, kconf the (17,) per-keypoint confidence -
        at 3-5 m the model still emits coordinates for limbs it cannot really
        see, so the confidence is what keeps those guesses out of the math.

        `boxes` are the person boxes the cheap person detector already found
        on this frame. With them, pose runs on a padded crop per person: the
        person fills the network input instead of a letterboxed wide frame, so
        keypoints at 3-5 m are markedly better, and each pass costs 60-70 ms
        instead of 150-200 ms. Without boxes it is one full-frame pass (what
        the tests and ad-hoc checks use).
        """
        if not self.pose_ready:
            return []
        if not boxes:
            return self._pose_pass(frame, conf, 0, 0)
        h, w = frame.shape[:2]
        targets = sorted(((float(b[0]), float(b[1]), float(b[2]), float(b[3])) for b in boxes),
                         key=lambda b: max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1]),
                         reverse=True)[:MAX_POSE_PEOPLE]
        out = []
        for (x1, y1, x2, y2) in targets:
            pad = POSE_CROP_PAD * max(x2 - x1, y2 - y1)
            cx1, cy1 = int(max(0, x1 - pad)), int(max(0, y1 - pad))
            cx2, cy2 = int(min(w, x2 + pad)), int(min(h, y2 + pad))
            if cx2 - cx1 < 48 or cy2 - cy1 < 64:
                continue
            out.extend(self._pose_pass(frame[cy1:cy2, cx1:cx2], conf, cx1, cy1))
        # A wrong person box must not silently blind the threat pipeline: if the
        # crops found nobody, fall back to the full frame once (rare, and the
        # extra cost only happens on frames that would otherwise be blind).
        return out or self._pose_pass(frame, conf, 0, 0)

    def _pose_pass(self, image, conf: float, dx: float, dy: float):
        """One pose inference on `image`, keypoints shifted by (dx, dy)."""
        try:
            with self._pose_run_lock:
                res = self._pose_model.predict(image, imgsz=self.imgsz_pose, conf=conf, classes=[0],
                                               device=self.device, verbose=False)[0]
        except Exception:
            log.exception("pose inference failed")
            return []
        out = []
        kps_all = res.keypoints
        for i, b in enumerate(res.boxes):
            x1, y1, x2, y2 = (float(v) for v in b.xyxy[0].tolist())
            kps, kconf = None, None
            if kps_all is not None and i < len(kps_all):
                kps = kps_all.xy[i].float().cpu().numpy()        # (17, 2), crop pixels
                if kps_all.conf is not None:
                    kconf = kps_all.conf[i].float().cpu().numpy()  # (17,)
                if dx or dy:
                    kps = kps + np.array([dx, dy], dtype=float)  # back to frame pixels
            out.append((x1 + dx, y1 + dy, x2 + dx, y2 + dy, float(b.conf[0]), kps, kconf))
        return out


# --------------------------------------------------------------------- threat logic
L_EAR, R_EAR = 3, 4
# shoulder -> wrist reach is ~1.55 shoulder widths in humans; used to tell a
# foreshortened "pointing at the lens" arm from a side-on extended one.
REACH_RATIO = 1.55
DEFAULT_SENSITIVITY = 0.45


def _lerp(a, b, s):
    return a + (b - a) * s


def _clamp(v, lo=0.0, hi=1.0):
    return max(lo, min(hi, v))


def _ramp(v, lo, hi):
    """0 at lo, 1 at hi, linear between (lo < hi)."""
    if hi <= lo:
        return 1.0 if v >= hi else 0.0
    return _clamp((v - lo) / (hi - lo))


def tuning(sensitivity: float = DEFAULT_SENSITIVITY) -> dict:
    """Map the one dashboard slider (0..1) onto every gun-detection threshold.

    0.0 is strict - only an unmistakable gun arms the alarm; 1.0 is maximally
    sensitive - it arms fast and forgives keypoint noise and side-on aims.
    The middle is tuned for a real revolver at arm's length, 3-5 m from a
    laptop or Pi camera.
    """
    s = _clamp(float(sensitivity))
    return {
        "sensitivity": s,
        # stage 1 - an arm pointed into the lens
        "aim_max_deg": _lerp(11.0, 22.0, s),
        "straight_min": _lerp(0.82, 0.66, s),
        "short_min": _lerp(0.10, 0.06, s),
        "short_max": _lerp(0.68, 0.58, s),
        "offaxis_max": _lerp(0.24, 0.38, s),
        "kp_min": _lerp(0.38, 0.24, s),
        "min_person_h": _lerp(130.0, 80.0, s),
        # stage 2 - a gun at the end of that arm
        "gun_min": _lerp(0.63, 0.55, s),
        "aspect_min": _lerp(2.1, 1.5, s),
        "contrast_min": _lerp(0.10, 0.045, s),
        "local_dark_c": _lerp(15.0, 10.0, s),    # grey levels darker than its own neighbourhood
        "grip_min": _lerp(0.20, 0.12, s),        # skin beside the mass: it is being held
        "skin_max": _lerp(0.30, 0.45, s),
        "align_max_deg": _lerp(22.0, 34.0, s),
        "zone_skin_max": _lerp(0.42, 0.58, s),   # a hand filling the corridor is not a gun
        "edge_gate": _lerp(0.020, 0.012, s),     # no hard outline = shadow, not steel
        # stage 3 - how much proof before the klaxon
        "confirm_passes": 3 if s < 0.50 else 2,
        "warn_passes": 2 if s < 0.60 else 1,
    }


def _dist(a, b):
    return float(np.hypot(a[0] - b[0], a[1] - b[1]))


def _head_px(kps, kconf, shoulder_w):
    """Head width in pixels: ear-to-ear when the model sees it, else from the shoulders."""
    if kconf is not None and min(kconf[L_EAR], kconf[R_EAR]) >= 0.3:
        ear = _dist(kps[L_EAR], kps[R_EAR])
        if ear > 6:
            return ear / 0.85            # ears sit just inside the head silhouette
    return max(shoulder_w * 0.42, 10.0)  # head is ~42% of biacromial width


def _conf_vec(kconf, n=17, fallback=1.0):
    if kconf is None:
        return np.full(n, fallback, float)
    kconf = np.asarray(kconf, float)
    if len(kconf) < n:
        return np.pad(kconf, (0, n - len(kconf)), constant_values=0.0)
    return kconf


def aim_candidates(kps, kconf, person_h, frame_w, frame_h, tune=None):
    """Arms that read as pointed into the lens, as a list of dicts.

    A person aiming at the camera is foreshortened: the shoulder->wrist
    distance collapses while the *direction* still lines up with the centre of
    the view. Both have to hold, which is why a hand raised beside the head or
    a side-on gesture stops being a candidate here instead of at the classifier.
    """
    if kps is None:
        return []
    tune = tune or tuning()
    kps = np.asarray(kps, dtype=float)
    if kps.shape[0] < 17:
        return []
    kc = _conf_vec(kconf)
    if person_h < tune["min_person_h"]:
        return []                       # too small in frame: geometry would be guesswork
    s_l, s_r = kps[L_SHOULDER], kps[R_SHOULDER]
    shoulder_w = _dist(s_l, s_r)
    if shoulder_w < 12 or min(kc[L_SHOULDER], kc[R_SHOULDER]) < tune["kp_min"]:
        return []
    head = _head_px(kps, kc, shoulder_w)
    # torso shade reference: a mass that is simply the same colour as the
    # clothes the person is wearing is clothing, not a held object
    mid_s = (s_l + s_r) / 2.0
    if min(kc[L_HIP], kc[R_HIP]) >= tune["kp_min"]:
        mid_h = (kps[L_HIP] + kps[R_HIP]) / 2.0
    else:
        mid_h = mid_s + np.array([0.0, shoulder_w * 1.6])
    chest_pt = mid_s + (mid_h - mid_s) * 0.3
    # principal point: the optical axis of an uncalibrated webcam hits the frame centre
    px, py = frame_w * 0.5, frame_h * 0.5
    reach = REACH_RATIO * shoulder_w
    out = []
    for si, ei, wi in ((R_SHOULDER, R_ELBOW, R_WRIST), (L_SHOULDER, L_ELBOW, L_WRIST)):
        if min(kc[si], kc[ei], kc[wi]) < tune["kp_min"]:
            continue
        s, e, w = kps[si], kps[ei], kps[wi]
        seg1, seg2, total = _dist(s, e), _dist(e, w), _dist(s, w)
        if seg1 < 6 or seg2 < 6 or total < 10:
            continue                    # collapsed keypoints (model guessed)
        if total / (seg1 + seg2) < tune["straight_min"]:
            continue                    # elbow folded away from the shoulder->wrist line
        short = total / reach
        if not tune["short_min"] <= short <= tune["short_max"]:
            continue                    # too short = noise, too long = side-on gesture
        ax, ay = w[0] - s[0], w[1] - s[1]
        cx, cy = px - s[0], py - s[1]
        na = math.hypot(ax, ay)
        nc = math.hypot(cx, cy)
        if na < 1e-3 or nc < 1e-3:
            continue
        err = math.degrees(math.acos(_clamp((ax * cx + ay * cy) / (na * nc), -1.0, 1.0)))
        if err > tune["aim_max_deg"]:
            continue                    # pointing somewhere else in the scene, not here
        if abs(w[0] - px) > tune["offaxis_max"] * frame_w:
            continue                    # hand far off the lens axis: pointing elsewhere
        if w[1] > 0.92 * frame_h or (w[1] - s[1]) > 0.55 * reach:
            continue                    # hand hanging at the floor / bottom of frame
        if w[1] > mid_h[1] + 0.10 * shoulder_w:
            continue                    # hand at or below the hips: low ready, not aimed here
        out.append({"wrist": w, "elbow": e, "shoulder": s, "head": head, "chest": chest_pt,
                    "short": short, "err_deg": err, "reach": reach})
    return out


def _corridor(frame, wrist, elbow, head):
    """Unwrap the wrist region into a horizontal strip along the arm axis.

    Working in the strip makes "a gun points along the arm" measurable as a
    plain horizontal extent. Returns (strip, pad, length, half_height, on_frame).
    """
    fh, fw = frame.shape[:2]
    v = np.asarray(wrist, float) - np.asarray(elbow, float)
    n = float(np.linalg.norm(v))
    if n < 1e-3:
        return None
    d = v / n
    # Generous window: pose keypoints at 3-5 m wander by a fifth of a head, and
    # a tight corridor then slices the gun in half instead of framing it.
    length = float(np.clip(head * 2.2, 16.0, 0.34 * fw))    # in front of the grip
    pad = float(np.clip(head * 1.15, 8.0, length))          # hand + grip behind the muzzle
    half = float(np.clip(head * 0.72, 6.0, 0.22 * fh))
    sw, sh = int(round(pad + length)), int(round(2 * half))
    if sw < 12 or sh < 8:
        return None
    wx, wy = float(wrist[0]), float(wrist[1])
    m = np.array([[d[0], d[1], -d[0] * wx - d[1] * wy + pad],
                  [-d[1], d[0], d[1] * wx - d[0] * wy + sh / 2.0]], float)
    strip = cv2.warpAffine(frame, m, (sw, sh), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
    inv = cv2.invertAffineTransform(m)
    on_frame = all(0 <= inv[0, 0] * x + inv[0, 1] * y + inv[0, 2] <= fw - 1
                   and 0 <= inv[1, 0] * x + inv[1, 1] * y + inv[1, 2] <= fh - 1
                   for x, y in ((0, 0), (sw - 1, 0), (0, sh - 1), (sw - 1, sh - 1)))
    return strip, pad, length, half, on_frame


_SKIN_CRCB = ((0, 135, 85), (255, 180, 135))    # YCrCb skin envelope


def _band_mean(mask, bbox, side, pad):
    """Mean of a thin band beside a bbox: what surrounds the object, side by side.

    A gun held in a hand has skin on ONE long side (the hand) and background on
    the other; the dark slot between two fingers has skin on BOTH long sides.
    That difference is what separates a real held object from a bare hand, and
    it needs measuring per side rather than as one ring average.
    """
    bx, by, bw, bh = bbox
    h, w = mask.shape[:2]
    if side == "above":
        y1, y2, x1, x2 = max(0, by - pad), by, bx, bx + bw
    elif side == "below":
        y1, y2, x1, x2 = by + bh, min(h, by + bh + pad), bx, bx + bw
    elif side == "hand":
        y1, y2, x1, x2 = by, by + bh, max(0, bx - pad), bx
    else:                                   # beyond the muzzle
        y1, y2, x1, x2 = by, by + bh, bx + bw, min(w, bx + bw + pad)
    if x2 - x1 < 1 or y2 - y1 < 1:
        return 0.0
    return float(mask[y1:y2, x1:x2].mean()) / 255.0


def gun_signature(frame, wrist, elbow, head=None, tune=None, chest=None):
    """Best gun score for a wrist, along the two plausible gun axes.

    The corridor is unwrapped along the line towards the lens (a gun aimed at
    the camera must point this way) and, if needed, along the forearm. It is
    anchored a third of a head behind the wrist and sized generously, because a
    pose keypoint at 3-5 m wanders by that much between frames: pinning a tight
    window to the raw point sliced the gun in half and made a real revolver
    flicker between armed and clear.
    """
    tune = tune or tuning()
    head = float(head or 40.0)
    w0 = np.asarray(wrist, float)
    fh, fw = frame.shape[:2]
    # The corridor is unwrapped along the line the gun would have to follow to
    # be pointed at the lens (wrist -> principal point), not along the forearm.
    # A forearm axis is rebuilt from two noisy keypoints, so a wrist keypoint
    # that wanders just 10 px rotates it enough to slide the corridor off the
    # gun; the direction to the camera centre only depends on the wrist itself.
    axes = []
    to_cam = np.array([fw * 0.5, fh * 0.5], float) - w0
    n_cam = float(np.linalg.norm(to_cam))
    if n_cam >= max(10.0, 0.6 * head):
        axes.append(to_cam / n_cam)
    v_arm = w0 - np.asarray(elbow, float)
    n_arm = float(np.linalg.norm(v_arm))
    if n_arm > 1e-3:
        axes.append(v_arm / n_arm)
    if not axes:
        return 0.0, {"score": 0.0, "reason": "no arm axis"}
    best_score, best_info = 0.0, None
    for d in axes:
        # The window is anchored a third of a head *behind* the wrist keypoint
        # and made big enough to hold the whole gun. Pose keypoints at 3-5 m
        # wander by that much; a tight window pinned to the raw point either
        # slices the gun in half or slides off it completely, which is how a
        # real aimed revolver used to flicker between armed and clear.
        anchor = w0 - d * ANCHOR_BACK * head
        back = anchor - d * max(head * 1.3, 14.0)
        score, info = _signature_at(frame, anchor, back, head, tune, chest)
        if best_info is None or score > best_score:
            best_score, best_info = score, info
        if best_score >= 0.80:          # unmistakable: no need for the second axis
            break
    if best_info is None:
        best_info = {"score": 0.0, "reason": "no gun-like mass in the wrist region"}
    return best_score, best_info


def _signature_at(frame, wrist, elbow, head, tune, chest):
    """Score one corridor placement, as (score 0..1, info). See gun_signature().

    Every mass in the wrist window that is darker than what sits immediately
    around it is measured and the most gun-like is kept, not the biggest. A gun
    has to pass as a solid object held in that hand: compact next to the head,
    thin (a body, hair or a shadow fills the window), starting at the hand with
    skin touching it, not skin itself, and either a barrel in line with the arm
    or a muzzle looking into the lens - a gun aimed at the camera is itself
    foreshortened, so insisting on a long silhouette would miss the very case
    this alarm exists for. Local contrast does the heavy lifting: a dark gun in
    front of a dark jumper is a hole in the brightness, while the jumper, hair
    or a shadow never stand out from themselves, which is what kept flagging
    bare hands before.
    """
    info = {"score": 0.0}
    got = _corridor(frame, wrist, elbow, head)
    if got is None:
        info["reason"] = "no corridor"
        return 0.0, info
    strip, pad, _length, _half, on_frame = got
    x0 = int(round(pad))
    if x0 >= strip.shape[1] - 4:
        info["reason"] = "corridor too short"
        return 0.0, info
    scale = 1.0 if strip.shape[1] <= 220 else max(0.4, 220.0 / strip.shape[1])
    if scale != 1.0:
        strip = cv2.resize(strip, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        x0 = int(round(x0 * scale))
    zone = strip[:, x0:]
    zh, zw = zone.shape[:2]
    if zw < 10 or zh < 8:
        info["reason"] = "zone too small"
        return 0.0, info
    gz = cv2.GaussianBlur(cv2.cvtColor(zone, cv2.COLOR_BGR2GRAY), (3, 3), 0)
    ycc = cv2.cvtColor(zone, cv2.COLOR_BGR2YCrCb)
    skin_map = cv2.inRange(ycc, _SKIN_CRCB[0], _SKIN_CRCB[1])
    edges = cv2.Canny(gz, 50, 150)
    zone_area = float(zw * zh)
    head_s = max(head * scale, 6.0)
    body = None
    if chest is not None:
        patch = _patch(frame, chest, max(4.0, head * 0.3))
        body = None if patch is None else float(cv2.cvtColor(
            patch.reshape(-1, 1, 3), cv2.COLOR_BGR2GRAY).mean())

    def clean(mask, close=True):
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
        return cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8)) if close else mask

    # Three readers of the same window: a mass that stands out from its own
    # neighbourhood at *gun* scale (tight and loose), and a mass that is simply
    # dark for this corridor. Either alone misses something - a long barrel is
    # its own neighbourhood, a matte gun in a bright room is not locally extreme.
    block = int(max(11, head_s * 0.8)) | 1
    adapt = cv2.adaptiveThreshold(gz, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                  cv2.THRESH_BINARY_INV, block, tune["local_dark_c"])
    masks = [clean(adapt, False), clean(adapt)]
    _thr, dark = cv2.threshold(gz, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    if 0.02 * 255 < float(dark.mean()) < 0.7 * 255:        # meaningless when the zone is flat
        masks.append(clean(dark))

    def scan(mask):
        n_lab, _lab, stats, _cent = cv2.connectedComponentsWithStats(mask, 8)
        pick, pick_like, n_ok = None, -1.0, 0
        for i in range(1, n_lab):
            bx, by, bw, bh, area = (int(stats[i][j]) for j in range(5))
            if area < 0.008 * zone_area:
                continue
            sel = (mask[by:by + bh, bx:bx + bw] > 0)
            if sel.sum() < 10:
                continue
            len_h, thick_h = bw / head_s, bh / head_s
            aspect = bw / max(bh, 1)
            if len_h > 2.6 or thick_h > 1.4:                   # a limb or a torso, not a handgun
                continue
            n_ok += 1
            sub = gz[by:by + bh, bx:bx + bw]
            ring = _ring(mask, (bx, by, bw, bh), int(max(4, 0.22 * head_s)))
            mean_in = float(sub[sel].mean())
            std_in = float(sub[sel].std())                        # bore/slide/highlights: a gun is not flat
            mean_ring = float(gz[ring > 0].mean()) if ring.any() else float(gz.mean())
            darkness = (mean_ring - mean_in) / 255.0             # a hole in the brightness
            skin_in = float(skin_map[by:by + bh, bx:bx + bw][sel].mean()) / 255.0
            skin_ring = float(skin_map[ring > 0].mean()) / 255.0 if ring.any() else 0.0
            if darkness < 0.02:                                  # nothing darker than around it
                continue
            if skin_in > 0.70:                                   # the mass *is* the hand
                continue
            if (bx + bw / 2.0) / max(zw, 1) > 0.85:              # floats away from the hand
                continue
            barrel = _ramp(aspect, tune["aspect_min"] * 0.8, 3.2) * (1.0 - _ramp(thick_h, 0.6, 1.2))
            muzzle = (1.0 - abs(aspect - 1.0)) * (1.0 - _ramp(max(len_h, thick_h), 0.9, 1.4)) \
                * _ramp(darkness, 0.05, 0.2)
            shape = max(barrel, muzzle)
            if shape <= 0.02:
                continue
            ed = float(edges[ring > 0].mean()) / 255.0 if ring.any() else 0.0
            size_fit = 1.0 - _ramp(max(len_h, thick_h), 0.9, 2.2)  # head-sized or smaller
            # Skin around the mass, measured per side. A held object has the
            # hand behind/below it; the dark slot between two fingers has skin
            # on both long sides. There is no free pass at the corridor edge -
            # that free pass is exactly what used to arm on bare hands.
            band = int(max(4, 0.25 * head_s))
            skin_above = _band_mean(skin_map, (bx, by, bw, bh), "above", band)
            skin_below = _band_mean(skin_map, (bx, by, bw, bh), "below", band)
            skin_beyond = _band_mean(skin_map, (bx, by, bw, bh), "beyond", band)
            grip = _ramp(skin_ring, tune["grip_min"] * 0.35, tune["grip_min"] * 1.6)
            not_hand = 1.0 - _ramp(skin_in, tune["skin_max"] * 0.35, tune["skin_max"])
            cloth = 0.0 if body is None else 1.0 - _ramp(
                abs(mean_in - body) / 255.0, 0.02, 0.12)         # just the shade of the jumper?
            like = 0.26 * _ramp(darkness, tune["contrast_min"] * 0.5, 0.18) \
                + 0.17 * _ramp(shape, 0.25, 0.9) + 0.13 * _ramp(ed, 0.02, 0.12) \
                + 0.10 * grip + 0.08 * _ramp(area / max(bw * bh, 1), 0.25, 0.7) \
                + 0.05 * size_fit + 0.08 * not_hand - 0.10 * cloth
            if like > pick_like:
                pick = {"bx": bx, "by": by, "bw": bw, "bh": bh, "area": area,
                        "fill": area / max(bw * bh, 1), "darkness": darkness, "skin_in": skin_in,
                        "skin_ring": skin_ring, "skin_above": skin_above,
                        "skin_below": skin_below, "skin_beyond": skin_beyond,
                        "edge": ed, "aspect": aspect, "len_h": len_h,
                        "thick_h": thick_h, "like": like, "shape": shape, "grip": grip,
                        "size_fit": size_fit, "cloth": cloth, "not_hand": not_hand,
                        "mean_in": mean_in, "std_in": std_in,
                        "kind": "barrel" if barrel >= muzzle else "muzzle"}
                pick_like = like
        return pick, pick_like, n_ok

    best, best_like, best_mask, blobs = None, -1.0, None, 0
    for mask in masks:
        p, like, n_ok = scan(mask)
        blobs += n_ok
        if like > best_like:
            best, best_like, best_mask = p, like, mask
    info.update(blobs=blobs, skin=round(float(skin_map.mean()) / 255.0, 2))
    if best is None:
        info["reason"] = "no gun-like mass in the wrist region"
        return 0.0, info

    mask = np.zeros_like(best_mask)
    y1, y2 = best["by"], best["by"] + best["bh"]
    x1, x2 = best["bx"], best["bx"] + best["bw"]
    mask[y1:y2, x1:x2] = best_mask[y1:y2, x1:x2]
    align_deg = _tilt(mask, tune["align_max_deg"]) if best["kind"] == "barrel" else 0.0
    zone_skin = float(skin_map.mean()) / 255.0
    info.update(darkness=round(best["darkness"], 3), aspect=round(best["aspect"], 2),
                len_head=round(best["len_h"], 2), thick_head=round(best["thick_h"], 2),
                edge=round(best["edge"], 3), fill=round(best["fill"], 2),
                skin_in=round(best["skin_in"], 2), skin_grip=round(best["skin_ring"], 2),
                skin_above=round(best["skin_above"], 2), skin_below=round(best["skin_below"], 2),
                zone_skin=round(zone_skin, 2),
                align_deg=round(align_deg, 1), kind=best["kind"], grip=round(best["grip"], 2),
                shape=round(best["shape"], 2), clothes=round(best["cloth"], 2),
                texture=round(best["std_in"] / 32.0, 2),
                on_frame=on_frame, scale=scale, w=zw, h=zh)
    if not on_frame:
        info["veto"] = "wrist region cut off by the frame edge"
        return min(0.34, 0.5 * best_like), info

    # ---- what a held gun is NOT -----------------------------------------
    # A dark slot with skin on both long sides is the gap between two fingers
    # (or a crease in a fist), not an object: a gun held in a hand has the hand
    # on one side and the scene on the other.
    if (best["kind"] == "barrel" and min(best["skin_above"], best["skin_below"]) >= 0.30
            and best["edge"] < 0.08):
        info["veto"] = "dark gap enclosed by skin (fingers), not a gun"
        return min(0.20, 0.30 * best_like), info
    # A bare hand pointed into the lens fills the corridor with skin; a gun
    # held in front of that hand replaces most of it with the gun itself.
    if zone_skin >= tune["zone_skin_max"]:
        info["veto"] = "the hand itself fills the corridor"
        return min(0.22, 0.30 * best_like), info

    score = 0.0
    score += 0.26 * _ramp(best["darkness"], tune["contrast_min"] * 0.6, 0.18)
    score += 0.17 * _ramp(best["shape"], 0.2, 0.85)
    score += 0.13 * _ramp(best["edge"], 0.02, 0.12)
    score += 0.08 * _ramp(best["fill"], 0.25, 0.7)
    score += 0.07 * _ramp(1.0 - align_deg / max(tune["align_max_deg"], 1.0), 0.15, 1.0)
    score += 0.10 * best["grip"]
    score += 0.05 * best["size_fit"]
    score += 0.08 * best["not_hand"]
    score -= 0.10 * best["cloth"]        # the mass is just the shade of the jumper
    # No hard outline anywhere around the mass = a soft shadow, not a solid
    # object. This is the single strongest guard against hands and shadows.
    gate = 0.15 + 0.85 * _ramp(best["edge"], tune["edge_gate"] * 0.5, tune["edge_gate"] * 1.8)
    score = float(min(max(score, 0.0), 1.0)) * gate
    info["gate"] = round(gate, 2)
    info["score"] = round(score, 3)
    log.debug("gun signature %s", info)
    return score, info


def _patch(frame, pt, radius):
    """Small square crop around a point, clamped to the frame."""
    h, w = frame.shape[:2]
    r = int(max(2, radius))
    x, y = int(pt[0]), int(pt[1])
    x1, y1 = max(0, x - r), max(0, y - r)
    x2, y2 = min(w, x + r), min(h, y + r)
    if x2 - x1 < 4 or y2 - y1 < 4:
        return None
    return frame[y1:y2, x1:x2]


def _ring(mask, bbox, pad=7):
    """Band of pixels immediately around a bounding box: what the object sits against."""
    bx, by, bw, bh = bbox
    outer = np.zeros(mask.shape, np.uint8)
    oy1, oy2 = max(0, by - pad), min(mask.shape[0], by + bh + pad)
    ox1, ox2 = max(0, bx - pad), min(mask.shape[1], bx + bw + pad)
    outer[oy1:oy2, ox1:ox2] = 255
    inner = np.zeros(mask.shape, np.uint8)
    inner[by:by + bh, bx:bx + bw] = 255
    return outer & cv2.bitwise_not(inner)


def _tilt(mask, align_max_deg):
    """Angle (degrees) between the mass's long side and the arm axis."""
    cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not cnts:
        return align_max_deg
    c = max(cnts, key=cv2.contourArea)
    if cv2.contourArea(c) < 8:
        return align_max_deg
    (_cx, _cy), (_rw, _rh), ang = cv2.minAreaRect(c)
    tilt = (90.0 - ang) if _rw >= _rh else ang
    return abs(((tilt + 45.0) % 90.0) - 45.0)
