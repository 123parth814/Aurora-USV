"""Download yolo11n.pt + yolo11n-pose.pt once into models/. Used by the launcher; safe to re-run."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from aurora import paths  # noqa: E402
from aurora.detector import MIN_MODEL_BYTES, download_model, POSE_URL  # noqa: E402


def prog_for(label):
    last = [-1]

    def prog(p):
        pct = int(p * 100)
        if pct // 10 != last[0]:
            last[0] = pct // 10
            print(f"  {label} {pct}%")
    return prog


def fetch(url: str, dest: str, label: str) -> int:
    if os.path.isfile(dest) and os.path.getsize(dest) >= MIN_MODEL_BYTES:
        print(f"{label} weights already present – nothing to download.")
        return 0
    print(f"Downloading {label} weights…")
    try:
        download_model(dest, url=url, progress=prog_for(label))
        print(f"{label} downloaded.")
        return 0
    except RuntimeError as e:
        print("WARNING:", e)
        print("Aurora will still start; it retries the download on launch while online.")
        return 1


def main() -> int:
    rc = 0
    rc |= fetch("https://github.com/ultralytics/assets/releases/download/v8.3.0/yolo11n.pt",
                paths.MODEL_PATH, "YOLO11n")
    rc |= fetch(POSE_URL, paths.POSE_MODEL_PATH, "gun-threat (pose)")
    return rc


if __name__ == "__main__":
    sys.exit(main())
