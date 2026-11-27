"""ESP32 DevKit V1 + HC-SR04 distance monitoring.

The manager polls the sonar firmware's JSON endpoint, validates and filters the
reading, classifies it against the operator's configurable bands and keeps the
history the dashboard plots. It never invents a live value: when the device is
unreachable the last successful reading and its timestamp stay visible, marked
stale, so a dead sensor can never be mistaken for a quiet river.

DEMO MODE is a separate, explicitly simulated source. Every payload it produces
carries ``simulated: True`` and the dashboard labels it; simulated readings are
never mixed into a live feed.
"""
import datetime as dt
import logging
import random
import threading
import time

from . import config as cfgmod
from . import devices

log = logging.getLogger("aurora.sonar")

ZONES = ("CRITICAL", "WARNING", "CAUTION", "NORMAL")
MAX_CM = 500.0          # HC-SR04 range is ~4 m; anything beyond is not a reading
MIN_CM = 2.0
HISTORY = 600           # points kept for the graph (~5 min at 500 ms)
FILTER_WINDOW = 5       # median window: rejects the odd echo spike
BACKOFF_MAX = 8.0


def zone_for(cm, thresholds: dict) -> str:
    if cm is None:
        return "UNKNOWN"
    try:
        cm = float(cm)
    except (TypeError, ValueError):
        return "UNKNOWN"
    crit = float(thresholds.get("critical_cm", 50.0))
    warn = float(thresholds.get("warn_cm", 100.0))
    caution = float(thresholds.get("caution_cm", 200.0))
    if cm < crit:
        return "CRITICAL"
    if cm < warn:
        return "WARNING"
    if cm <= caution:
        return "CAUTION"
    return "NORMAL"


def median(values):
    vals = sorted(float(v) for v in values if v is not None)
    if not vals:
        return None
    n = len(vals)
    mid = n // 2
    return vals[mid] if n % 2 else (vals[mid - 1] + vals[mid]) / 2.0


def thresholds_from(cfg: dict) -> dict:
    s = cfg.get("sonar", {}) or {}
    return {"caution_cm": float(s.get("caution_cm", 200.0)),
            "warn_cm": float(s.get("warn_cm", 100.0)),
            "critical_cm": float(s.get("critical_cm", 50.0))}


def validate_settings(current: dict, update: dict) -> dict:
    """Validate an operator update and return the merged sonar settings.

    Raises ValueError with an operator-readable message for anything that would
    make the dashboard lie (inverted bands, silly ports, unknown modes).
    """
    s = dict(current or {})
    if "enabled" in update:
        s["enabled"] = bool(update["enabled"])
    if "mode" in update:
        mode = str(update["mode"]).lower()
        if mode not in ("live", "demo", "off"):
            raise ValueError("Sonar mode must be live, demo or off.")
        s["mode"] = mode
    if "host" in update:
        host = (update.get("host") or "").strip()
        s["host"] = cfgmod.normalize_host(host) if host else ""
    if "port" in update:
        s["port"] = cfgmod.normalize_port(update["port"], 80)
    for key, default in (("distance_path", "/distance"), ("health_path", "/health")):
        if key in update:
            val = str(update[key] or default).strip()
            if not val.startswith("/"):
                val = "/" + val
            s[key] = val
    if "poll_ms" in update:
        try:
            poll = int(update["poll_ms"])
        except (TypeError, ValueError):
            raise ValueError("Poll interval must be a number of milliseconds.")
        if not 100 <= poll <= 5000:
            raise ValueError("Poll interval must be between 100 and 5000 ms.")
        s["poll_ms"] = poll
    if "timeout_s" in update:
        try:
            to = float(update["timeout_s"])
        except (TypeError, ValueError):
            raise ValueError("Timeout must be a number of seconds.")
        if not 0.5 <= to <= 15.0:
            raise ValueError("Timeout must be between 0.5 and 15 seconds.")
        s["timeout_s"] = round(to, 2)
    for key in ("critical_cm", "warn_cm", "caution_cm"):
        if key in update:
            try:
                v = float(update[key])
            except (TypeError, ValueError):
                raise ValueError(f"{key.replace('_cm', '')} threshold must be a number in centimetres.")
            if not 0 < v <= MAX_CM:
                raise ValueError(f"{key.replace('_cm', '')} threshold must be between 1 and {int(MAX_CM)} cm.")
            s[key] = v
    crit = float(s.get("critical_cm", 50.0))
    warn = float(s.get("warn_cm", 100.0))
    caution = float(s.get("caution_cm", 200.0))
    if not crit < warn < caution:
        raise ValueError("Thresholds must increase: critical < warning < caution "
                         f"(got {crit:g} / {warn:g} / {caution:g} cm).")
    return s


def _iso(ts: float = None) -> str:
    return dt.datetime.fromtimestamp(ts or time.time()).isoformat(timespec="seconds")


class SonarManager:
    def __init__(self, cfg: dict, on_event=None, publish=None, on_save=None):
        self.cfg = cfg
        self.on_event = on_event or (lambda *a, **k: None)
        self.publish = publish or (lambda payload: None)
        self.on_save = on_save or (lambda: None)
        s = cfg.setdefault("sonar", {})
        s.setdefault("enabled", True)
        s.setdefault("mode", "live")
        s.setdefault("host", "")
        s.setdefault("port", 80)
        s.setdefault("distance_path", "/distance")
        s.setdefault("health_path", "/health")
        s.setdefault("poll_ms", 500)
        s.setdefault("timeout_s", 2.5)
        s.setdefault("caution_cm", 200.0)
        s.setdefault("warn_cm", 100.0)
        s.setdefault("critical_cm", 50.0)

        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        self._history = []
        self._window = []
        self._status = "STARTING"
        self._zone = "UNKNOWN"
        self._distance = None
        self._filtered = None
        self._last_ok = None
        self._last_ok_epoch = None
        self._last_error = ""
        self._ip = ""
        self._latency_ms = None
        self._samples = 0
        self._reconnects = 0
        self._errors = 0
        self._device_status = ""
        self._backoff = 1.0
        self._last_try = 0.0
        self._demo_rng = random.Random(20261030)
        self._demo_target = 240.0
        self._demo_value = 240.0
        self._disturb_until = 0.0

    # ------------------------------------------------------------------ lifecycle
    def start(self):
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop = threading.Event()
            self._thread = threading.Thread(target=self._loop, name="sonar", daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 4.0):
        self._stop.set()
        t = self._thread
        if t and t.is_alive() and t is not threading.current_thread():
            t.join(timeout)

    def shutdown(self):
        self.stop()

    # ------------------------------------------------------------------ settings
    def settings(self) -> dict:
        with self._lock:
            return dict(self.cfg.get("sonar", {}))

    def update_settings(self, update: dict) -> dict:
        with self._lock:
            merged = validate_settings(self.cfg.get("sonar", {}), update)
            self.cfg["sonar"] = merged
        self.on_save()
        self._reset("Sonar settings updated")
        self.on_event("system", "normal", "Sonar configuration updated", source="SONAR")
        return merged

    def _reset(self, why: str = ""):
        with self._lock:
            self._window.clear()
            self._status = "STARTING"
            self._zone = "UNKNOWN"
            self._backoff = 1.0
            self._last_try = 0.0
            self._errors = 0
        if why:
            log.info("sonar reset: %s", why)

    # ------------------------------------------------------------------ loop
    def _effective_mode(self) -> str:
        s = self.cfg.get("sonar", {}) or {}
        if not s.get("enabled", True):
            return "off"
        if self.cfg.get("demo_mode"):
            return "demo"
        mode = str(s.get("mode", "live")).lower()
        return mode if mode in ("live", "demo", "off") else "off"

    def _loop(self):
        while not self._stop.is_set():
            mode = self._effective_mode()
            poll = max(0.1, float(self.settings().get("poll_ms", 500)) / 1000.0)
            if mode == "off":
                with self._lock:
                    self._status = "DISABLED"
                self._stop.wait(0.5)
                continue
            if mode == "demo":
                self._tick_demo()
                self._stop.wait(poll)
                continue
            host = (self.settings().get("host") or "").strip()
            if not host:
                with self._lock:
                    self._status = "WAITING_FOR_ADDRESS"
                    self._last_error = "No sonar address configured (Devices page)."
                self._stop.wait(1.0)
                continue
            try:
                self._tick_live()
            except Exception as e:  # noqa
                log.exception("sonar poll crashed")
                self._record_failure(f"sonar poll error: {e}")
            # errors wait out the backoff; healthy polling uses the interval
            with self._lock:
                wait = poll if self._errors == 0 else max(poll, self._backoff)
            self._stop.wait(wait)

    def _tick_live(self):
        s = self.settings()
        url_kind = "health" if not s.get("distance_path") else "distance"
        try:
            url = devices.sonar_url({"sonar": s}, url_kind)
        except ValueError as e:
            self._record_failure(str(e))
            return
        started = time.perf_counter()
        res = devices.resolve(s.get("host", ""))
        with self._lock:
            self._ip = res.get("ip", "")
        if not res["ok"]:
            self._record_failure(res["error"])
            return
        try:
            status, raw, _headers = devices._get(url, float(s.get("timeout_s", 2.5)))
        except Exception as e:  # noqa
            self._record_failure(f"sonar unreachable at {res.get('ip') or s.get('host')}: {e}")
            return
        latency = round((time.perf_counter() - started) * 1000.0, 1)
        if status != 200:
            self._record_failure(f"sonar answered HTTP {status}")
            return
        try:
            import json
            payload = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            self._record_failure("sonar reply was not JSON (wrong endpoint path?)")
            return
        self._accept(payload, latency, simulated=False)

    def _tick_demo(self):
        now = time.time()
        # Smooth drift plus occasional close passes, so the gauge and the alert
        # bands get exercised. Clearly simulated - never shown as live.
        if now > self._disturb_until:
            if self._demo_rng.random() < 0.02:
                self._disturb_until = now + self._demo_rng.uniform(4, 10)
                self._demo_target = self._demo_rng.uniform(25, 95)
            else:
                self._demo_target = self._demo_rng.uniform(150, 330)
        self._demo_value += (self._demo_target - self._demo_value) * 0.25
        self._demo_value += self._demo_rng.uniform(-3, 3)
        cm = max(MIN_CM + 1, self._demo_value)
        payload = {"device": "AURORA_SONAR", "distance_cm": round(cm, 1),
                   "status": "ACTIVE", "simulated": True,
                   "timestamp": _iso(now), "mode": "DEMO"}
        self._accept(payload, latency=None, simulated=True)

    def _accept(self, payload: dict, latency, simulated: bool):
        now = time.time()
        status_txt = str(payload.get("status", "ACTIVE")).upper()
        raw_cm = payload.get("distance_cm")
        if status_txt in ("INVALID", "UNAVAILABLE", "ERROR", "FAILED"):
            self._record_failure(f"sensor reports {status_txt}"
                                 + (f": {payload.get('error')}" if payload.get("error") else ""))
            return
        try:
            cm = float(raw_cm)
        except (TypeError, ValueError):
            self._record_failure("sonar reply did not contain a numeric distance_cm")
            return
        if not MIN_CM <= cm <= MAX_CM:
            self._record_failure(f"invalid distance {cm:g} cm (outside {MIN_CM:g}-{MAX_CM:g} cm)")
            return
        thresholds = thresholds_from(self.cfg)
        with self._lock:
            self._window.append(cm)
            if len(self._window) > FILTER_WINDOW:
                self._window.pop(0)
            smooth = median(self._window)
            prev_zone = self._zone
            prev_status = self._status
            self._distance = cm
            self._filtered = round(float(smooth), 1)
            self._zone = zone_for(smooth, thresholds)
            self._status = "ONLINE"
            self._device_status = status_txt
            self._last_ok = _iso(now)
            self._last_ok_epoch = now
            self._latency_ms = latency
            self._samples += 1
            self._errors = 0
            self._backoff = 1.0
            self._last_error = ""
            if prev_status not in ("ONLINE", "STARTING"):
                self._reconnects += 1
            self._history.append({"t": int(now * 1000), "cm": round(cm, 1),
                                  "filtered": round(float(smooth), 1)})
            if len(self._history) > HISTORY:
                self._history = self._history[-HISTORY:]
            zone = self._zone
            first_ok = prev_status in ("STARTING", "WAITING_FOR_ADDRESS")
        if first_ok:
            self.on_event("connect", "normal",
                          f"Sonar online at {self.ip() or self.settings().get('host')} "
                          f"({self.settings().get('distance_path', '/distance')})", source="SONAR")
        elif prev_status not in ("ONLINE",):
            self.on_event("connect", "normal", "Sonar reconnected", source="SONAR")
        if zone != prev_zone:
            self._zone_event(zone, smooth, thresholds, simulated)
        self.publish({"type": "sonar", "time": _iso(now)})

    def _zone_event(self, zone, cm, thresholds, simulated: bool):
        sim = " [SIMULATED]" if simulated else ""
        if zone == "CRITICAL":
            self.on_event("sonar", "critical",
                          f"SONAR CRITICAL: {cm:.0f} cm below {thresholds['critical_cm']:g} cm{sim}",
                          source="SONAR")
        elif zone == "WARNING":
            self.on_event("sonar", "warning",
                          f"Sonar warning: {cm:.0f} cm below {thresholds['warn_cm']:g} cm{sim}",
                          source="SONAR")
        elif zone == "CAUTION":
            self.on_event("sonar", "warning",
                          f"Sonar caution: {cm:.0f} cm (inside {thresholds['warn_cm']:g}-"
                          f"{thresholds['caution_cm']:g} cm){sim}", source="SONAR")
        else:
            self.on_event("sonar", "normal", f"Sonar clear: {cm:.0f} cm{sim}", source="SONAR")

    def _record_failure(self, message: str):
        with self._lock:
            self._last_error = message
            self._errors += 1
            prev = self._status
            self._status = "OFFLINE"
            self._backoff = min(self._backoff * 2.0, BACKOFF_MAX)
            self._last_try = time.time()
            errors = self._errors
        if prev in ("ONLINE", "STARTING"):
            self.on_event("error", "critical", f"Sonar unreachable: {message}", source="SONAR")
        elif errors in (5, 20, 60):
            self.on_event("error", "warning",
                          f"Sonar still unreachable ({errors} failed polls): {message}", source="SONAR")
        self.publish({"type": "sonar", "time": _iso()})

    # ------------------------------------------------------------------ read API
    def ip(self) -> str:
        with self._lock:
            return self._ip

    def status(self) -> dict:
        now = time.time()
        thresholds = thresholds_from(self.cfg)
        mode = self._effective_mode()
        with self._lock:
            age = (now - self._last_ok_epoch) if self._last_ok_epoch else None
            poll = max(0.1, float(self.settings().get("poll_ms", 500)) / 1000.0)
            stale_after = max(3.0, 4.0 * poll)
            status = self._status
            if status == "ONLINE" and age is not None and age > stale_after:
                status = "STALE"
            live = status == "ONLINE" and mode == "live"
            return {
                "device": "AURORA_SONAR",
                "enabled": bool(self.cfg.get("sonar", {}).get("enabled", True)),
                "mode": mode,
                "simulated": mode == "demo",
                "status": status if mode != "off" else "DISABLED",
                "live": live,
                # Anything other than a fresh ONLINE sample is stale: the last
                # reading may still be shown, but never as a live value.
                "stale": (status if mode != "off" else "DISABLED") != "ONLINE",
                "zone": self._zone,
                "distance_cm": None if self._distance is None else round(self._distance, 1),
                "filtered_cm": self._filtered,
                "thresholds": thresholds,
                "host": self.cfg.get("sonar", {}).get("host", ""),
                "ip": self._ip,
                "port": int(self.cfg.get("sonar", {}).get("port", 80)),
                "distance_path": self.cfg.get("sonar", {}).get("distance_path", "/distance"),
                "health_path": self.cfg.get("sonar", {}).get("health_path", "/health"),
                "poll_ms": int(self.cfg.get("sonar", {}).get("poll_ms", 500)),
                "timeout_s": float(self.cfg.get("sonar", {}).get("timeout_s", 2.5)),
                "latency_ms": self._latency_ms,
                "last_ok": self._last_ok,
                "last_ok_age_s": None if age is None else round(age, 1),
                "last_sample_at": self._last_ok,
                "device_status": self._device_status,
                "error": self._last_error,
                "samples": self._samples,
                "reconnects": self._reconnects,
                "consecutive_errors": self._errors,
                "history": list(self._history[-240:]),
            }
