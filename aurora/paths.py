"""Resolve application directories independent of the current working directory."""
import os
import sys


def app_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def resource_dir() -> str:
    """Where bundled read-only resources (static files) live."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return os.path.join(sys._MEIPASS, "aurora")
    return os.path.dirname(os.path.abspath(__file__))


APP = app_dir()
CONFIG_PATH = os.path.join(APP, "config.json")
MODELS_DIR = os.path.join(APP, "models")
VIDEOS_DIR = os.path.join(APP, "videos")
EVIDENCE_DIR = os.path.join(APP, "evidence")
SAMPLE_DIR = os.path.join(APP, "assets", "sample")
LOGS_DIR = os.path.join(APP, "logs")
DATA_DIR = os.path.join(APP, "data")
DB_PATH = os.path.join(DATA_DIR, "aurora.db")
FIRMWARE_DIR = os.path.join(APP, "firmware")
MODEL_PATH = os.path.join(MODELS_DIR, "yolo11n.pt")
POSE_MODEL_PATH = os.path.join(MODELS_DIR, "yolo11n-pose.pt")
STATIC_DIR = os.path.join(resource_dir(), "static")

# Evidence is filed by category so the operator can browse detections and
# system alerts separately (the old flat evidence/ folder is still read).
EVIDENCE_CATEGORIES = ("human_detections", "firearm_detections",
                       "system_alerts", "event_clips")


def evidence_dir(category: str = None) -> str:
    """Folder for a category, created on demand."""
    path = os.path.join(EVIDENCE_DIR, category) if category else EVIDENCE_DIR
    os.makedirs(path, exist_ok=True)
    return path
