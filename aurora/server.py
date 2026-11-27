"""Flask dashboard + JSON API + MJPEG output."""
import json
import logging
import os
import queue
import threading
import time

from flask import Flask, Response, abort, jsonify, request, send_file, send_from_directory
from werkzeug.utils import secure_filename

from . import config, devices, paths
from .engine import VIDEO_EXT, placeholder_jpeg
from .evidence import purge_evidence

log = logging.getLogger("aurora.server")


def create_app(engine, on_shutdown=None) -> Flask:
    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = 4 * 1024 * 1024 * 1024
    no_signal = placeholder_jpeg("NO SIGNAL", "Select a source and press Start / Connect")
    stopped = placeholder_jpeg("STREAM STOPPED", "Press Start to resume")

    def ok(**kw):
        return jsonify({"ok": True, **kw})

    def err(msg, code=400):
        return jsonify({"ok": False, "error": str(msg)}), code

    @app.get("/")
    def landing():
        return send_from_directory(paths.STATIC_DIR, "landing.html")

    @app.get("/dashboard")
    def dashboard():
        return send_from_directory(paths.STATIC_DIR, "index.html")

    @app.get("/devices")
    def devices_page():
        return send_from_directory(paths.STATIC_DIR, "devices.html")

    @app.get("/network")
    def network_page():
        return send_from_directory(paths.STATIC_DIR, "network.html")

    @app.get("/evidence-browser")
    def evidence_page():
        return send_from_directory(paths.STATIC_DIR, "evidence.html")

    @app.get("/static/<path:name>")
    def static_files(name):
        return send_from_directory(paths.STATIC_DIR, name)

    @app.get("/api/status")
    def status():
        return jsonify(engine.status())

    @app.get("/api/events")
    def events():
        return jsonify(engine.events(int(request.args.get("since", 0))))

    @app.get("/api/stream")
    def stream():
        """Server-sent events: threat transitions reach the dashboard instantly."""
        def gen():
            q = engine.alerts.subscribe()
            try:
                yield "retry: 2000\n\n"
                while not engine._shutdown.is_set():
                    try:
                        payload = q.get(timeout=15.0)
                        yield f"data: {json.dumps(payload, default=str)}\n\n"
                    except queue.Empty:
                        yield ": keep-alive\n\n"        # keeps proxies/browsers warm
            finally:
                engine.alerts.unsubscribe(q)
        return Response(gen(), mimetype="text/event-stream",
                        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    @app.get("/api/evidence")
    def evidence():
        category = request.args.get("category") or None
        if category and category not in paths.EVIDENCE_CATEGORIES:
            return err("Unknown evidence category", 404)
        limit = request.args.get("limit", 200)
        try:
            limit = max(1, min(int(limit), 1000))
        except ValueError:
            limit = 200
        return jsonify(engine.evidence_items(category=category, limit=limit))

    @app.get("/api/evidence/summary")
    def evidence_summary():
        return jsonify(engine.evidence_summary())

    @app.post("/api/evidence/purge")
    def evidence_purge():
        d = request.get_json(silent=True) or {}
        ev = engine.cfg.get("evidence", {}) or {}
        try:
            days = int(d.get("days", ev.get("retention_days", 30)) or 0)
            max_mb = int(d.get("max_total_mb", ev.get("max_total_mb", 2048)) or 0)
        except (TypeError, ValueError):
            return err("days and max_total_mb must be numbers")
        if days < 0 or max_mb < 0:
            return err("Retention values cannot be negative")
        result = purge_evidence(paths.EVIDENCE_DIR, days=days, max_total_mb=max_mb)
        engine.event("system", f"Evidence retention applied: {result['deleted']} file(s) removed, "
                               f"{result['freed_bytes'] / 1048576:.1f} MB freed")
        return ok(**result, summary=engine.evidence_summary())

    @app.get("/evidence/<path:name>")
    def evidence_file(name):
        base = os.path.realpath(paths.EVIDENCE_DIR)
        target = os.path.realpath(os.path.join(base, name))
        if not target.startswith(base + os.sep) or not os.path.isfile(target):
            abort(404)
        return send_file(target, conditional=True)

    # ------------------------------------------------------------------ timeline
    @app.get("/api/timeline")
    def timeline():
        try:
            limit = max(1, min(int(request.args.get("limit", 100)), 500))
        except ValueError:
            limit = 100
        severity = request.args.get("severity") or None
        if severity and severity not in ("normal", "warning", "detection", "critical"):
            return err("Unknown severity", 400)
        since = request.args.get("since")
        try:
            since = float(since) if since else None
        except ValueError:
            return err("since must be a unix timestamp", 400)
        rows = engine.timeline(limit=limit, severity=severity, etype=request.args.get("type") or None,
                               since=since)
        store_ok = bool(engine.store is not None and engine.store.available)
        return jsonify({"events": rows, "store": store_ok})

    # ------------------------------------------------------------------ sonar
    @app.get("/api/sonar")
    def sonar_status():
        return jsonify(engine.sonar_status())

    @app.post("/api/sonar/config")
    def sonar_config():
        d = request.get_json(silent=True) or {}
        try:
            s = engine.set_sonar_settings(d)
            return ok(settings=s, sonar=engine.sonar_status())
        except ValueError as e:
            return err(e)
        except Exception as e:  # noqa
            log.exception("sonar config failed")
            return err(e, 500)

    @app.post("/api/demo")
    def demo_mode():
        d = request.get_json(silent=True) or {}
        on = bool(d.get("enabled", False))
        engine.set_demo_mode(on)
        return ok(demo_mode=on, status=engine.status())

    @app.post("/api/sonar/demo")
    def sonar_demo():
        d = request.get_json(silent=True) or {}
        on = bool(d.get("enabled", d.get("on", False)))
        engine.set_demo_mode(on)
        return ok(demo_mode=on, sonar=engine.sonar_status())

    # ------------------------------------------------------------------ devices / network
    @app.get("/api/camera")
    def camera_status():
        return jsonify(engine.camera_status())

    @app.post("/api/camera/config")
    def camera_config():
        """Persist camera addressing (no stream restart)."""
        d = request.get_json(silent=True) or {}
        cam = engine.cfg.setdefault("camera", {})
        try:
            if "host" in d:
                host = str(d.get("host") or "").strip()
                cam["host"] = config.normalize_host(host) if host else ""
            if "port" in d:
                cam["port"] = config.normalize_port(d["port"], 81)
            for key, default in (("stream_path", "/stream"), ("health_path", "/health")):
                if key in d:
                    val = str(d.get(key) or default).strip()
                    cam[key] = val if val.startswith("/") else "/" + val
        except ValueError as e:
            return err(e)
        engine.save_cfg()
        engine.event("system", "Camera configuration updated")
        return ok(camera=engine.camera_status())

    @app.post("/api/camera/connect")
    def camera_connect():
        d = request.get_json(silent=True) or {}
        try:
            url = engine.connect_camera(d.get("host"), d.get("port"), d.get("stream_path"))
            return ok(url=url, status=engine.status())
        except ValueError as e:
            return err(e)
        except Exception as e:  # noqa
            log.exception("camera connect failed")
            return err(e, 500)

    @app.get("/api/network/diagnostics")
    def network_diagnostics():
        return jsonify(engine.diagnostics())

    @app.post("/api/devices/test")
    def device_test():
        d = request.get_json(silent=True) or {}
        target = str(d.get("target", "both")).lower()
        if target not in ("camera", "sonar", "both"):
            return err("target must be camera, sonar or both")
        try:
            if target == "camera":
                cam = engine.cfg.get("camera", {}) or {}
                host = d.get("host") or cam.get("host", "")
                port = d.get("port") or cam.get("port", 81)
                res = devices.probe(host, int(port), cam.get("health_path", "/health"), 2.5, "camera")
                return ok(result=devices.classify_probe(res, "camera"))
            if target == "sonar":
                son = engine.cfg.get("sonar", {}) or {}
                host = d.get("host") or son.get("host", "")
                port = d.get("port") or son.get("port", 80)
                res = devices.probe(host, int(port), son.get("distance_path", "/distance"), 2.5, "sonar")
                return ok(result=devices.classify_probe(res, "sonar"))
            return ok(result=engine.diagnostics())
        except (ValueError, TypeError) as e:
            return err(e)

    @app.post("/api/devices/discover")
    def device_discover():
        try:
            found = engine.discover_devices()
            return ok(found=found, count=len(found))
        except Exception as e:  # noqa
            log.exception("discovery failed")
            return err(e, 500)

    # ------------------------------------------------------------------ firearm model
    @app.get("/api/firearm")
    def firearm_status():
        return jsonify(engine.firearm_status())

    @app.post("/api/firearm")
    def firearm_config():
        d = request.get_json(silent=True) or {}
        try:
            cfg = engine.set_firearm_settings(d)
            return ok(settings=cfg, firearm=engine.firearm_status())
        except ValueError as e:
            return err(e)
        except Exception as e:  # noqa
            log.exception("firearm config failed")
            return err(e, 500)

    @app.get("/video_feed")
    def video_feed():
        def gen():
            seq = -1
            last_placeholder = 0.0
            while not engine._shutdown.is_set():
                jpg, seq2 = engine.wait_jpeg(seq, 1.0)
                if engine._shutdown.is_set():
                    return
                if seq2 == seq:
                    # Nothing new. Re-sending the same JPEG as fast as the loop
                    # could run used to flood the socket (and the browser) with
                    # duplicates, which made the whole dashboard drag. Only the
                    # placeholder is worth repeating, at a calm 1.2 fps.
                    if jpg is not None:
                        continue
                    now = time.monotonic()
                    if now - last_placeholder < 0.8:
                        continue
                    last_placeholder = now
                else:
                    seq = seq2
                if jpg is None:
                    jpg = stopped if not engine.running else no_signal
                yield (b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: " +
                       str(len(jpg)).encode() + b"\r\n\r\n" + jpg + b"\r\n")
        return Response(gen(), mimetype="multipart/x-mixed-replace; boundary=frame",
                        headers={"Cache-Control": "no-store"})

    @app.get("/api/snapshot.jpg")
    def snapshot():
        jpg = engine.snapshot_jpeg()
        if jpg is None:
            return err("no frame yet", 404)
        return Response(jpg, mimetype="image/jpeg")

    @app.get("/api/cameras")
    def cameras():
        return jsonify(engine.scan_cameras())

    @app.get("/api/videos")
    def videos():
        items = []
        for d, label in ((paths.SAMPLE_DIR, "sample"), (paths.VIDEOS_DIR, "mine")):
            try:
                for n in sorted(os.listdir(d)):
                    if n.lower().endswith(VIDEO_EXT):
                        items.append({"name": n, "path": os.path.join(d, n), "group": label})
            except OSError:
                pass
        return jsonify(items)

    @app.post("/api/source")
    def source():
        d = request.get_json(silent=True) or {}
        try:
            engine.set_source(d.get("type", ""), d.get("value", ""))
            return ok(status=engine.status())
        except ValueError as e:
            return err(e)
        except Exception as e:  # noqa
            log.exception("set_source failed")
            return err(e, 500)

    @app.post("/api/upload")
    def upload():
        f = request.files.get("file")
        if not f or not f.filename:
            return err("No file received")
        name = secure_filename(f.filename)
        if not name.lower().endswith(VIDEO_EXT):
            return err("Unsupported file type. Use MP4, AVI, MOV, MKV, M4V, WEBM or WMV.")
        os.makedirs(paths.VIDEOS_DIR, exist_ok=True)
        dest = os.path.join(paths.VIDEOS_DIR, name)
        tmp = dest + ".part"
        f.save(tmp)
        os.replace(tmp, dest)
        try:
            engine.set_source("file", dest)
        except ValueError as e:
            return err(e)
        return ok(path=dest, status=engine.status())

    @app.post("/api/start")
    def start():
        try:
            engine.start()
            return ok()
        except ValueError as e:
            return err(e)

    @app.post("/api/stop")
    def stop():
        engine.stop()
        return ok()

    @app.post("/api/reconnect")
    def reconnect():
        try:
            engine.reconnect()
            return ok()
        except ValueError as e:
            return err(e)

    @app.post("/api/alert/ack")
    def alert_ack():
        """Silence the current notification after the operator has seen it."""
        snap = engine.acknowledge_alert()
        return ok(alert=snap, status=engine.status())

    @app.post("/api/settings")
    def settings():
        d = request.get_json(silent=True) or {}
        if "confidence" in d:
            engine.set_confidence(d["confidence"])
        if "detect_enabled" in d:
            engine.set_detect(bool(d["detect_enabled"]))
        if "gun_detect" in d:
            engine.set_gun_detect(bool(d["gun_detect"]))
        if "gun_sensitivity" in d:
            try:
                engine.set_sensitivity(float(d["gun_sensitivity"]))
            except (TypeError, ValueError):
                return err("gun_sensitivity must be a number between 0 and 1")
        if "record_evidence" in d:
            engine.set_record_evidence(bool(d["record_evidence"]))
        if "rotation" in d:
            try:
                engine.set_rotation(int(d["rotation"]))
            except (TypeError, ValueError):
                return err("rotation must be 0, 90, 180 or 270")
        if "overlay" in d:
            engine.set_overlay(bool(d["overlay"]))
        if "demo_mode" in d:
            engine.set_demo_mode(bool(d["demo_mode"]))
        if isinstance(d.get("evidence"), dict):
            ev = engine.cfg.setdefault("evidence", {})
            upd = d["evidence"]
            try:
                if "retention_days" in upd:
                    days = int(upd["retention_days"])
                    if not 0 <= days <= 3650:
                        raise ValueError
                    ev["retention_days"] = days
                if "max_total_mb" in upd:
                    mb = int(upd["max_total_mb"])
                    if not 0 <= mb <= 1_000_000:
                        raise ValueError
                    ev["max_total_mb"] = mb
                if "save_human" in upd:
                    ev["save_human"] = bool(upd["save_human"])
                if "human_cooldown_s" in upd:
                    cd = float(upd["human_cooldown_s"])
                    if not 1 <= cd <= 3600:
                        raise ValueError
                    ev["human_cooldown_s"] = cd
            except (TypeError, ValueError):
                return err("Invalid evidence retention value")
            engine.save_cfg()
            engine.event("system", "Evidence retention settings updated")
        return ok(status=engine.status())

    @app.post("/api/rotate")
    def rotate():
        """One button: rotate the video another 90° clockwise (persists)."""
        rot = engine.rotate()
        return ok(rotation=rot, status=engine.status())

    @app.post("/api/model/retry")
    def model_retry():
        engine.det.start_loading()
        if bool(engine.cfg.get("gun_detect", True)):
            engine.det.ensure_pose()
        return ok()

    @app.post("/api/shutdown")
    def shutdown():
        threading.Thread(target=lambda: (time.sleep(0.3), on_shutdown() if on_shutdown else None),
                         daemon=True).start()
        return ok()

    return app
