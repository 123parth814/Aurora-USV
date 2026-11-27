"""Persistent settings stored in config.json next to the application."""
import json
import os
import threading
from urllib.parse import urlparse

from . import paths

DEFAULTS = {
    "port": 8765,
    "source": {"type": "auto", "value": ""},   # auto | webcam | file | stream
    "last_pi_url": "",
    "confidence": 0.35,
    "detect_enabled": True,
    "gun_detect": True,          # pose-based "gun aimed at camera" alarm
    "gun_sensitivity": 0.45,     # 0 strict (no false alarms) .. 1 maximally sensitive
    "record_evidence": True,     # save photo + clip to the event folders
    "rotation": 0,               # 0 | 90 | 180 | 270 (inverted camera -> 180)
    "autostart": True,
    "loop_video": True,
    "auto_reconnect": True,
    "jpeg_quality": 80,
    "inference_size": 640,
    "open_browser": True,
    "overlay": True,             # AI-annotated feed on; off = original video
    "demo_mode": False,          # DEMO: simulated sonar, clearly labelled, never mixed with live
    # ESP32-CAM (AI Thinker) - firmware in firmware/esp32_cam
    "camera": {"host": "", "port": 81, "stream_path": "/stream", "health_path": "/health"},
    # ESP32 DevKit V1 + HC-SR04 - firmware in firmware/esp32_sonar
    "sonar": {
        "enabled": True,
        "mode": "live",         # live | demo | off
        "host": "", "port": 80,
        "distance_path": "/distance",
        "health_path": "/health",
        "poll_ms": 500,
        "timeout_s": 2.5,
        # configurable bands (cm): > caution NORMAL, warn..caution CAUTION,
        # critical..warn WARNING, below critical CRITICAL
        "caution_cm": 200.0,
        "warn_cm": 100.0,
        "critical_cm": 50.0,
    },
    # Optional trained firearm-detection weights. Empty = unavailable (no pretence).
    "firearm": {"enabled": False, "model_path": "", "confidence": 0.5, "imgsz": 640},
    "evidence": {
        "save_human": True,
        "human_cooldown_s": 20.0,
        "retention_days": 30,
        "max_total_mb": 2048,
    },
}

# Nested settings are merged key by key, so a config.json written by an older
# version keeps working and new defaults are picked up automatically.
DICT_KEYS = ("source", "camera", "sonar", "firearm", "evidence")

_lock = threading.Lock()


def normalize_stream_url(text: str) -> str:
    """Accept '192.168.1.50', '192.168.1.50:8000' or a full URL; return a full URL."""
    t = (text or "").strip()
    if not t:
        raise ValueError("Enter the Raspberry Pi IP address or stream URL.")
    if "://" not in t:
        t = "http://" + t
    u = urlparse(t)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError("Stream URL must be http:// or https://")
    host = f"[{u.hostname}]" if ":" in u.hostname else u.hostname
    path = u.path if u.path not in ("", "/") else "/video_feed"
    port = u.port
    if port is None and u.path in ("", "/"):
        port = 8000                      # bare IP -> Aurora's Pi server default
    netloc = f"{host}:{port}" if port else host
    return f"{u.scheme}://{netloc}{path}" + (f"?{u.query}" if u.query else "")


def load(path: str = None) -> dict:
    path = path or paths.CONFIG_PATH
    cfg = json.loads(json.dumps(DEFAULTS))
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        for k, v in data.items():
            if k in DICT_KEYS and isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    except FileNotFoundError:
        pass
    except Exception:
        # corrupt config: keep a copy and fall back to defaults
        try:
            os.replace(path, path + ".corrupt")
        except OSError:
            pass
    return cfg


def normalize_host(text: str) -> str:
    """Accept '192.168.1.50', 'esp32cam.local', 'host:81' or a URL; return the bare host."""
    t = (text or "").strip()
    if not t:
        raise ValueError("Enter the device IP address or hostname (e.g. 192.168.1.50).")
    if "://" in t:
        t = t.split("://", 1)[1]
    t = t.split("/", 1)[0]
    if "@" in t:
        t = t.rsplit("@", 1)[1]
    host = t.rsplit(":", 1)[0] if t.count(":") == 1 else t
    host = host.strip().strip("[]")
    if not host or any(c.isspace() for c in host):
        raise ValueError(f"'{text}' is not a valid IP address or hostname.")
    return host


def normalize_port(value, default: int) -> int:
    try:
        port = int(value) if value not in (None, "") else int(default)
    except (TypeError, ValueError):
        raise ValueError("Port must be a number between 1 and 65535.")
    if not 1 <= port <= 65535:
        raise ValueError("Port must be a number between 1 and 65535.")
    return port


def save(cfg: dict, path: str = None) -> None:
    path = path or paths.CONFIG_PATH
    with _lock:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
        os.replace(tmp, path)
