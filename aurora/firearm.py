"""Optional dedicated firearm-detection model.

YOLO11n (the person model) has 80 COCO classes and none of them is a firearm.
The pose pipeline in ``detector.py`` is an aim-geometry heuristic and is labelled
as such. Real firearm detection therefore needs separately trained, validated
weights; this module loads them when the operator supplies a path, and otherwise
reports UNAVAILABLE. It never substitutes a general-purpose model and claims it
detects weapons.

A model whose class names contain no firearm class is rejected at load time for
the same reason: pointing yolo11n.pt at this slot must not turn "person" boxes
into weapon alerts.

Every detection carries ``requires_verification: True``: the output is a model
prediction, not a confirmed fact.
"""
import logging
import os
import threading
import time

log = logging.getLogger("aurora.firearm")

FIREARM_WORDS = ("firearm", "gun", "handgun", "pistol", "revolver", "rifle",
                 "shotgun", "weapon", "smg", "submachine", "carbine", "ak47", "m4")


def looks_like_firearm_class(name: str) -> bool:
    n = (name or "").lower()
    return any(w in n for w in FIREARM_WORDS)


class FirearmDetector:
    def __init__(self, cfg: dict, models_dir: str = ""):
        self.cfg = cfg
        self.models_dir = models_dir
        f = cfg.setdefault("firearm", {})
        f.setdefault("enabled", False)
        f.setdefault("model_path", "")
        f.setdefault("confidence", 0.5)
        f.setdefault("imgsz", 640)
        self.state = "idle"          # idle | unavailable | loading | ready | error
        self.message = "Firearm model not configured"
        self.classes = []
        self.device = "cpu"
        self.inference_ms = 0.0
        self.last_detections = []
        self.last_detection_ts = None
        self._model = None
        self._lock = threading.Lock()
        self._run_lock = threading.Lock()
        self._thread = None

    # ------------------------------------------------------------------ config
    def resolved_path(self) -> str:
        p = (self.cfg.get("firearm", {}) or {}).get("model_path", "") or ""
        if p and not os.path.isabs(p):
            p = os.path.join(self.models_dir or os.getcwd(), p)
        return p

    def configure(self, update: dict) -> dict:
        f = self.cfg.setdefault("firearm", {})
        if "enabled" in update:
            f["enabled"] = bool(update["enabled"])
        if "model_path" in update:
            f["model_path"] = str(update.get("model_path") or "").strip()
        if "confidence" in update:
            try:
                c = float(update["confidence"])
            except (TypeError, ValueError):
                raise ValueError("Firearm confidence must be a number between 0.05 and 0.99.")
            if not 0.05 <= c <= 0.99:
                raise ValueError("Firearm confidence must be between 0.05 and 0.99.")
            f["confidence"] = round(c, 2)
        if "imgsz" in update:
            try:
                v = int(update["imgsz"])
            except (TypeError, ValueError):
                raise ValueError("Inference size must be 320, 480 or 640.")
            if v not in (320, 480, 640):
                raise ValueError("Inference size must be 320, 480 or 640.")
            f["imgsz"] = v
        self.reload()
        return dict(f)

    def reload(self):
        with self._lock:
            self._model = None
            self.state = "idle"
            self.classes = []
            self.message = "Firearm model not loaded"
        if (self.cfg.get("firearm", {}) or {}).get("enabled"):
            self.start_loading()

    # ------------------------------------------------------------------ loading
    def start_loading(self):
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self._load, name="firearm-loader", daemon=True)
            self._thread.start()

    def _set(self, state, message):
        self.state, self.message = state, message
        log.info("firearm model: %s - %s", state, message)

    def _load(self):
        f = self.cfg.get("firearm", {}) or {}
        if not f.get("enabled"):
            self._set("idle", "Firearm detection is switched off")
            return
        path = self.resolved_path()
        if not path:
            self._set("unavailable", "No firearm model path configured. Supply validated weights "
                                     "in Devices > Firearm model (models/README.md).")
            return
        if not os.path.isfile(path):
            self._set("unavailable", f"Firearm weights not found: {path}. "
                                     "Dedicated firearm detection stays unavailable until they exist.")
            return
        try:
            self._set("loading", f"Loading {os.path.basename(path)}…")
            import numpy as np
            from ultralytics import YOLO

            device = "cpu"
            try:
                import torch
                if torch.cuda.is_available():
                    device = "cuda"
            except Exception:  # noqa
                pass
            model = YOLO(path)
            names = model.names
            names = list(names.values()) if isinstance(names, dict) else list(names)
            firearms = [n for n in names if looks_like_firearm_class(str(n))]
            if not firearms:
                self._set("error", "This model has no firearm classes "
                                   f"({', '.join(map(str, names[:8]))}…). It is not a firearm detector; "
                                   "no weapon detection will be reported.")
                return
            imgsz = int(f.get("imgsz", 640))
            model.predict(np.zeros((imgsz, imgsz, 3), np.uint8), imgsz=imgsz, device=device,
                          verbose=False)
            with self._lock:
                self._model = model
                self.classes = [str(n) for n in names]
                self.device = device
            self._set("ready", f"{os.path.basename(path)} loaded ({device.upper()}) · "
                               f"classes: {', '.join(map(str, firearms))}")
        except Exception as e:  # noqa
            log.exception("firearm model load failed")
            with self._lock:
                self._model = None
            self._set("error", f"Firearm model failed to load: {e}")

    @property
    def ready(self) -> bool:
        return self.state == "ready" and self._model is not None

    # ------------------------------------------------------------------ inference
    def detect(self, frame) -> list:
        """Run the model; returns [] when unavailable. Never raises."""
        if not self.ready:
            return []
        f = self.cfg.get("firearm", {}) or {}
        conf = float(f.get("confidence", 0.5))
        imgsz = int(f.get("imgsz", 640))
        t0 = time.perf_counter()
        try:
            with self._run_lock:
                res = self._model.predict(frame, imgsz=imgsz, conf=conf, device=self.device,
                                          verbose=False)[0]
        except Exception:
            log.exception("firearm inference failed")
            return []
        out = []
        names = res.names or {}
        for b in res.boxes:
            label = str(names.get(int(b.cls[0]), int(b.cls[0])))
            if not looks_like_firearm_class(label):
                continue
            x1, y1, x2, y2 = (float(v) for v in b.xyxy[0].tolist())
            out.append({"label": label, "confidence": round(float(b.conf[0]), 3),
                        "box": [x1, y1, x2, y2], "requires_verification": True})
        self.inference_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        with self._lock:
            self.last_detections = out
            if out:
                self.last_detection_ts = time.time()
        return out

    # ------------------------------------------------------------------ status
    def status(self) -> dict:
        f = self.cfg.get("firearm", {}) or {}
        with self._lock:
            return {
                "enabled": bool(f.get("enabled")),
                "state": self.state,
                "message": self.message,
                "model_path": self.resolved_path(),
                "model_name": os.path.basename(self.resolved_path()) or "",
                "classes": list(self.classes),
                "device": self.device,
                "confidence": float(f.get("confidence", 0.5)),
                "imgsz": int(f.get("imgsz", 640)),
                "inference_ms": self.inference_ms,
                "detections": [dict(d) for d in self.last_detections],
                "last_detection": self.last_detection_ts,
                "labels": {
                    "detection": "POTENTIAL FIREARM DETECTION",
                    "verify": "REQUIRES OPERATOR VERIFICATION",
                },
            }

    def shutdown(self):
        t = self._thread
        if t and t.is_alive():
            t.join(timeout=3)
