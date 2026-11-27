"""Automatic evidence capture: one photo + one short clip per armed alarm.

The inference thread only hands frames over and asks for a capture; writing the
JPEG and assembling the clip happen on their own thread, so an alarm never
stalls detection. A ring buffer of the newest annotated frames gives every clip
a pre-roll, so the seconds *before* the gun appeared are on file too.

Files land in <app>/evidence/threat_<date>_<time>.{jpg,mp4,json}; the JSON
sidecar records the sensitivity and the measured gun signature, which is what
makes field tuning (the dashboard slider) reviewable afterwards.
"""
import collections
import datetime as dt
import json
import logging
import os
import threading
import time

import cv2
import numpy as np

log = logging.getLogger("aurora.evidence")

PRE_SECONDS = 3.0      # kept before the alarm fires
POST_SECONDS = 6.0     # kept after it
MAX_BUFFER = 240       # frames; at CPU frame rates this is well over pre+post
COOLDOWN = 15.0        # one capture per threat, not one per frame
WAIT_SLACK = 3.0       # extra seconds to let the last post-roll frames arrive

# Evidence is filed by category. The prefix keeps filenames sortable and tells
# the operator at a glance which subsystem raised the capture.
CATEGORY_PREFIX = {"human_detections": "human", "firearm_detections": "firearm",
                   "system_alerts": "alert", "event_clips": "clip"}


def _stamp(t=None) -> str:
    return dt.datetime.fromtimestamp(t or time.time()).strftime("%Y%m%d_%H%M%S")


def category_dir(root: str, category: str = None) -> str:
    return os.path.join(root, category) if category else root


def list_evidence(root: str) -> list:
    """Every evidence file under `root`, newest first, with its category."""
    items = []
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            p = os.path.join(dirpath, name)
            try:
                st = os.stat(p)
            except OSError:
                continue
            rel = os.path.relpath(p, root).replace(os.sep, "/")
            category = rel.split("/", 1)[0] if "/" in rel else ""
            items.append({"name": name, "category": category, "rel": rel,
                          "size": st.st_size, "mtime": st.st_mtime})
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return items


def purge_evidence(root: str, days: int = 0, max_total_mb: int = 0) -> dict:
    """Delete evidence older than `days` and the oldest files above the size cap.

    Returns {'deleted': n, 'freed_bytes': n}. Only files under `root` are ever
    touched, so the caller decides the storage boundary.
    """
    deleted, freed = 0, 0
    items = list_evidence(root)
    cutoff = time.time() - float(days) * 86400.0 if days else 0
    keep = []
    for it in items:
        if cutoff and it["mtime"] < cutoff:
            try:
                os.remove(os.path.join(root, it["rel"]))
                deleted += 1
                freed += it["size"]
            except OSError:
                pass
        else:
            keep.append(it)
    if max_total_mb:
        cap = float(max_total_mb) * 1024 * 1024
        total = sum(i["size"] for i in keep)
        for it in sorted(keep, key=lambda x: x["mtime"]):       # oldest first
            if total <= cap:
                break
            try:
                os.remove(os.path.join(root, it["rel"]))
                deleted += 1
                freed += it["size"]
                total -= it["size"]
            except OSError:
                pass
    return {"deleted": deleted, "freed_bytes": freed}


class EvidenceRecorder:
    def __init__(self, out_dir: str, pre_seconds: float = PRE_SECONDS,
                 post_seconds: float = POST_SECONDS, enabled: bool = True):
        self.out_dir = out_dir
        self.pre = float(pre_seconds)
        self.post = float(post_seconds)
        self.enabled = bool(enabled)
        self.count = 0
        self.last = None
        self.busy = False
        self._buf = collections.deque(maxlen=MAX_BUFFER)     # (mono ts, jpeg bytes)
        self._lock = threading.Lock()
        self._start = 0.0
        self._last_capture = 0.0
        self._last_capture_by_cat = {}
        self._threads = []

    # ------------------------------------------------------------------ feed
    def offer(self, jpeg: bytes):
        """Called for every annotated frame the dashboard gets shown."""
        if not self.enabled:
            return
        with self._lock:
            self._buf.append((time.monotonic(), jpeg))

    def _window(self, pre: float, post: float):
        """Buffered frames from (alarm - pre) to (alarm + post)."""
        with self._lock:
            items = list(self._buf)
        return [(t, b) for (t, b) in items if self._start - pre <= t <= self._start + post]

    # ------------------------------------------------------------------ capture
    def capture(self, meta: dict, on_done=None, category: str = None,
                cooldown: float = COOLDOWN):
        """Save the photo now, assemble the clip on a background thread.

        `category` files the capture in evidence/<category>/ (see
        paths.EVIDENCE_CATEGORIES). Without it the files land directly in
        out_dir, which is what the unit tests and older captures use.

        Returns the handle dict (paths, clip still filling) or None when the
        alarm was refused (disabled, or inside the cooldown of the last one).
        """
        if not self.enabled:
            return None
        now = time.time()
        key = category or "default"
        if cooldown and now - self._last_capture_by_cat.get(key, 0.0) < cooldown:
            log.debug("evidence capture skipped (cooldown)")
            return None
        self._last_capture_by_cat[key] = now
        self._last_capture = now
        self._start = time.monotonic()
        out_dir = category_dir(self.out_dir, category)
        try:
            os.makedirs(out_dir, exist_ok=True)
        except OSError as e:
            log.error("cannot create evidence folder: %s", e)
            return None
        prefix = CATEGORY_PREFIX.get(category or "", "threat")
        base = self._free_name(_stamp(now), prefix, out_dir)
        jpg = os.path.join(out_dir, base + ".jpg")
        handle = {"jpg": jpg, "clip": None, "base": base, "category": category,
                  "dir": out_dir}
        frame = self._decode(self._newest())
        try:
            if frame is not None:
                cv2.imwrite(jpg, frame, [cv2.IMWRITE_JPEG_QUALITY, 95])
            else:
                handle["jpg"] = None
        except Exception:  # noqa
            log.exception("evidence photo write failed")
            handle["jpg"] = None
        self.count += 1
        self.last = dict(handle, time=now, meta=dict(meta or {}), clip_pending=True)
        t = threading.Thread(target=self._write_clip, args=(handle, meta or {}, on_done),
                             name="evidence-clip", daemon=True)
        self._threads.append(t)
        self.busy = True
        t.start()
        return handle

    @staticmethod
    def _free_name(stamp: str, prefix: str, out_dir: str) -> str:
        base, i = f"{prefix}_{stamp}", 1
        while os.path.exists(os.path.join(out_dir, base + ".jpg")):
            base = f"{prefix}_{stamp}_{i}"
            i += 1
        return base

    def _newest(self):
        with self._lock:
            return self._buf[-1][1] if self._buf else None

    @staticmethod
    def _decode(jpeg):
        if not jpeg:
            return None
        return cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)

    # ------------------------------------------------------------------ clip
    def _write_clip(self, handle: dict, meta: dict, on_done):
        start = self._start
        try:
            while time.monotonic() < start + self.post + WAIT_SLACK:
                if self._latest_ts() >= start + self.post:
                    break
                time.sleep(0.1)
            frames = [f for f in (self._decode(b) for (_t, b) in self._window(self.pre, self.post))
                      if f is not None]
            handle["clip"] = (self._encode_clip(frames, handle["base"], handle.get("dir") or self.out_dir)
                              if len(frames) >= 4 else None)
            if handle["clip"]:
                self.last = dict(self.last or {}, clip=handle["clip"], clip_pending=False)
            self._sidecar(handle, meta)
        except Exception:  # noqa
            log.exception("evidence clip failed")
        finally:
            self.busy = False
            if on_done:
                try:
                    on_done({k: v for (k, v) in handle.items() if k != "base"})
                except Exception:  # noqa
                    log.exception("evidence callback failed")

    def _latest_ts(self):
        with self._lock:
            return self._buf[-1][0] if self._buf else 0.0

    def _encode_clip(self, frames, base: str, out_dir: str = None):
        out_dir = out_dir or self.out_dir
        h, w = frames[0].shape[:2]
        fps = float(np.clip(len(frames) / max(self.pre + self.post, 0.1), 2.0, 30.0))
        for fourcc, ext in (("mp4v", ".mp4"), ("MJPG", ".avi")):
            path = os.path.join(out_dir, base + ext)
            vw = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*fourcc), fps, (w, h))
            if not vw.isOpened():
                vw.release()
                continue
            try:
                for f in frames:
                    vw.write(f)
            finally:
                vw.release()
            if os.path.isfile(path) and os.path.getsize(path) > 0:
                return path
        log.error("no OpenCV video encoder available in this build")
        return None

    def _sidecar(self, handle: dict, meta: dict):
        rec = {"time": dt.datetime.now().isoformat(timespec="seconds"),
               "fps_clip": round(len(self._window(self.pre, self.post)) / max(self.pre + self.post, 0.1), 1),
               "photo": handle["jpg"], "clip": handle["clip"], "alarm": meta}
        try:
            out_dir = handle.get("dir") or self.out_dir
            with open(os.path.join(out_dir, handle["base"] + ".json"), "w", encoding="utf-8") as f:
                json.dump(rec, f, indent=2, default=str)
        except OSError as e:
            log.warning("could not write evidence sidecar: %s", e)

    # ------------------------------------------------------------------ shutdown
    def wait(self, timeout: float = 4.0):
        for t in self._threads:
            if t.is_alive():
                t.join(timeout)
