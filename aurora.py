"""Run Aurora directly (used by Launch_AURORA.bat and PyInstaller)."""
import argparse
import sys

from aurora.main import run


def main() -> int:
    p = argparse.ArgumentParser(description="TRINETRA FOUNDATION - AURORA surveillance console")
    p.add_argument("--no-browser", action="store_true", help="do not open the dashboard automatically")
    p.add_argument("--port", type=int, default=None, help="override the port from config.json")
    args = p.parse_args()
    return run(open_browser=False if args.no_browser else None, port=args.port)


if __name__ == "__main__":
    sys.exit(main())
