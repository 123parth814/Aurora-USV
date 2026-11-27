"""Aurora-USV entry point: single-instance guard, logging, server, browser launch."""
import logging
import logging.handlers
import os
import sys
import threading
import time
import urllib.request
import webbrowser

from . import config as cfgmod
from . import paths
from .db import EventStore
from .detector import Detector
from .engine import Engine
from .evidence import purge_evidence
from .firearm import FirearmDetector
from .server import create_app
from .sonar import SonarManager


def protect_console():
    """Windows consoles default to cp1252; the banner would crash when redirected to a file."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def setup_logging():
    os.makedirs(paths.LOGS_DIR, exist_ok=True)
    h = logging.handlers.RotatingFileHandler(os.path.join(paths.LOGS_DIR, "aurora.log"),
                                             maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(h)
    c = logging.StreamHandler()
    c.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))
    c.setLevel(logging.ERROR)
    root.addHandler(c)
    logging.getLogger("werkzeug").setLevel(logging.WARNING)


def already_running(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=2) as r:
            return b"AURORA" in r.read()
    except Exception:
        return False


def run(open_browser: bool = None, config_path: str = None, port: int = None):
    protect_console()
    setup_logging()
    log = logging.getLogger("aurora")
    cfg = cfgmod.load(config_path)
    port = port or int(cfg.get("port", 8765))
    if open_browser is None:
        open_browser = bool(cfg.get("open_browser", True))
    url = f"http://127.0.0.1:{port}/"

    if already_running(port):
        print("AURORA is already running - opening the existing dashboard.")
        if open_browser:
            webbrowser.open(url)
        return 0

    from werkzeug.serving import make_server
    for category in paths.EVIDENCE_CATEGORIES:
        try:
            paths.evidence_dir(category)     # the documented evidence/ layout exists on first run
        except OSError:
            log.warning("could not create evidence folder %s", category)
    det = Detector(imgsz=int(cfg.get("inference_size", 640)))
    store = EventStore(paths.DB_PATH)
    firearm = FirearmDetector(cfg, paths.MODELS_DIR)
    engine = Engine(cfg, det, config_path, store=store, firearm=firearm)

    def on_sonar_event(kind, severity, description, source="SONAR", confidence=None):
        engine.event(kind, description, source=source, confidence=confidence, severity=severity)

    sonar = SonarManager(cfg, on_event=on_sonar_event, publish=engine.alerts.publish,
                         on_save=engine.save_cfg)
    engine.sonar = sonar
    holder = {}

    def shutdown():
        log.info("shutdown requested")
        try:
            engine.shutdown()
        finally:
            if "srv" in holder:
                holder["srv"].shutdown()

    app = create_app(engine, on_shutdown=shutdown)
    try:
        srv = make_server("127.0.0.1", port, app, threaded=True)
    except OSError as e:
        print(f"ERROR: port {port} is in use by another program ({e}). Change \"port\" in config.json.")
        log.error("port in use: %s", e)
        return 2
    holder["srv"] = srv

    det.start_loading()                      # background: never blocks the dashboard
    if bool(cfg.get("gun_detect", True)):
        det.ensure_pose()                    # loaded up front so the first alarm is not late
    if (cfg.get("firearm", {}) or {}).get("enabled"):
        firearm.start_loading()              # only loads when weights are configured
    sonar.start()
    engine.event("startup", "AURORA started - TRINETRA FOUNDATION surveillance console",
                 source="SYSTEM")

    def retention_worker():
        """Apply the configured evidence retention now and then every 6 hours."""
        while not engine._shutdown.is_set():
            try:
                ev = cfg.get("evidence", {}) or {}
                res = purge_evidence(paths.EVIDENCE_DIR, days=int(ev.get("retention_days", 30)),
                                     max_total_mb=int(ev.get("max_total_mb", 2048)))
                store.purge_older_than(int(ev.get("retention_days", 30)))
                if res["deleted"]:
                    log.info("retention removed %d evidence files", res["deleted"])
            except Exception:  # noqa
                log.exception("evidence retention failed")
            for _ in range(6 * 60 * 30):          # 6 h, but wake on shutdown
                if engine._shutdown.wait(2.0):
                    return

    threading.Thread(target=retention_worker, name="retention", daemon=True).start()

    def initial_source():
        s = cfg.get("source", {})
        stype, value = s.get("type", "auto"), s.get("value", "")
        try:
            if stype == "auto":
                stype, value = engine.resolve_auto()
                persist = False
            else:
                persist = False
            if stype == "none":
                engine.event("system", engine.auto_note)
                return
            engine.set_source(stype, value, persist=persist, start=bool(cfg.get("autostart", True)))
        except Exception as e:  # noqa
            log.exception("initial source failed")
            engine.src_error = str(e)
            engine.src_state = "error"
            engine.event("error", f"Saved source could not be started: {e}")

    threading.Thread(target=initial_source, name="init-source", daemon=True).start()

    print("=" * 62)
    print(" TRINETRA FOUNDATION")
    print(" AURORA - AUTONOMOUS SURVEILLANCE & MONITORING SYSTEM")
    print(f" Opening:   {url}   (landing screen -> ENTER CONSOLE)")
    print(" Keep this window open while Aurora runs.")
    print(" Close it (or press Exit in the dashboard) to stop Aurora.")
    print("=" * 62)
    def open_when_ready():
        """Open the browser only after the backend actually answers."""
        for _ in range(60):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=1) as r:
                    if r.status == 200:
                        webbrowser.open(url)
                        return
            except Exception:
                pass
            time.sleep(0.5)
        log.warning("backend did not answer in 30 s; open %s manually", url)

    if open_browser:
        threading.Thread(target=open_when_ready, name="open-browser", daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        engine.shutdown()
    log.info("Aurora stopped cleanly")
    print("Aurora stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(run())
