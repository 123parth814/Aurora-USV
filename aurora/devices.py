"""Device reachability, mDNS resolution, LAN discovery and network diagnostics.

A mobile hotspot is not a friendly network: it hands out new IP addresses after
a restart and may block client-to-client traffic entirely. Nothing here assumes
an address is stable - every check resolves the configured host again, measures
the round trip and returns the reason when it fails, so the dashboard can say
why a device is unreachable instead of showing a stale reading.

All requests are plain HTTP with short timeouts. No third-party dependency.
"""
import concurrent.futures
import json
import logging
import socket
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse

log = logging.getLogger("aurora.devices")

DEFAULT_TIMEOUT = 2.5
MAX_SCAN_HOSTS = 254
SCAN_WORKERS = 32


def build_url(host: str, port: int, path: str, scheme: str = "http") -> str:
    host = (host or "").strip()
    if not host:
        raise ValueError("No device address configured.")
    if "://" not in host:
        host = f"{scheme}://{host}"
    u = urlparse(host)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError(f"'{host}' is not a valid device address.")
    netloc = f"[{u.hostname}]" if ":" in u.hostname else u.hostname
    if u.port:
        netloc += f":{u.port}"
    elif port:
        netloc += f":{int(port)}"
    p = path or "/health"
    if not p.startswith("/"):
        p = "/" + p
    return f"{scheme}://{netloc}{p}"


def camera_stream_url(cfg: dict) -> str:
    cam = cfg.get("camera", {}) or {}
    return build_url(cam.get("host", ""), int(cam.get("port", 81)), cam.get("stream_path", "/stream"))


def camera_health_url(cfg: dict) -> str:
    cam = cfg.get("camera", {}) or {}
    return build_url(cam.get("host", ""), int(cam.get("port", 81)), cam.get("health_path", "/health"))


def sonar_url(cfg: dict, which: str = "health") -> str:
    s = cfg.get("sonar", {}) or {}
    path = s.get("health_path", "/health") if which == "health" else s.get("distance_path", "/distance")
    return build_url(s.get("host", ""), int(s.get("port", 80)), path)


def resolve(host: str) -> dict:
    """Resolve a hostname (including mDNS '.local') to an address.

    Windows resolves '.local' names only when the mDNS responder is reachable;
    failure is reported, never guessed around.
    """
    host = (host or "").strip()
    if not host:
        return {"ok": False, "host": "", "ip": "", "error": "no address configured"}
    if "://" in host:
        host = urlparse(host).hostname or ""
    try:
        infos = socket.getaddrinfo(host, None)
        ips = sorted({i[4][0] for i in infos})
        ip = next((a for a in ips if ":" not in a), ips[0])
        return {"ok": True, "host": host, "ip": ip, "error": ""}
    except socket.gaierror as e:
        return {"ok": False, "host": host, "ip": "", "error": f"cannot resolve '{host}' ({e.strerror or e})"}


def _get(url: str, timeout: float):
    req = urllib.request.Request(url, headers={"User-Agent": "Aurora-TRINETRA",
                                               "Accept": "application/json,text/plain,*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read(8192)
        return r.status, raw, dict(r.headers)


def probe(host: str, port: int, path: str, timeout: float = DEFAULT_TIMEOUT,
          device: str = "") -> dict:
    """GET a device endpoint and report reachability, latency and payload.

    `device` is 'camera' or 'sonar' and only affects labelling of the result.
    """
    started = time.perf_counter()
    out = {"device": device, "host": host, "port": port, "path": path, "reachable": False,
           "status": None, "latency_ms": None, "ip": "", "payload": None,
           "checked_at": time.time(), "url": "", "error": ""}
    res = resolve(host)
    out["ip"] = res.get("ip", "")
    if not res["ok"]:
        out["error"] = res["error"]
        return out
    try:
        url = build_url(host, port, path)
        out["url"] = url
        status, raw, headers = _get(url, timeout)
        out["latency_ms"] = round((time.perf_counter() - started) * 1000.0, 1)
        out["status"] = status
        out["reachable"] = 200 <= status < 300
        ctype = (headers.get("Content-Type") or "").lower()
        text = raw.decode("utf-8", "replace").strip()
        try:
            out["payload"] = json.loads(text) if text else None
        except ValueError:
            out["payload"] = {"raw": text[:400], "content_type": ctype}
        if not out["reachable"]:
            out["error"] = f"device answered HTTP {status}"
    except urllib.error.HTTPError as e:
        out["status"] = e.code
        out["latency_ms"] = round((time.perf_counter() - started) * 1000.0, 1)
        out["error"] = f"HTTP {e.code} {e.reason}"
    except urllib.error.URLError as e:
        out["error"] = f"cannot reach {host}:{port} ({e.reason})"
    except socket.timeout:
        out["error"] = f"timed out after {timeout:.1f}s ({host}:{port})"
    except Exception as e:  # noqa
        out["error"] = f"{e.__class__.__name__}: {e}"
    return out


def classify_probe(result: dict, kind: str) -> dict:
    """Turn a raw probe into a human diagnostic, including payload checks."""
    payload = result.get("payload") if isinstance(result.get("payload"), dict) else {}
    device_name = str(payload.get("device", "")).upper()
    expected = {"camera": "AURORA_CAM", "sonar": "AURORA_SONAR"}.get(kind)
    result["responding"] = bool(result.get("reachable"))
    result["recognised"] = bool(expected and device_name == expected)
    if result["recognised"]:
        result["summary"] = f"{device_name} online in {result.get('latency_ms')} ms"
    elif result["reachable"]:
        result["summary"] = ("Reachable, but it did not identify as an AURORA device "
                             "(check the health endpoint path)")
    else:
        result["summary"] = result.get("error") or "unreachable"
    if kind == "sonar" and payload:
        result["device_status"] = payload.get("status")
        result["device_distance_cm"] = payload.get("distance_cm")
    if kind == "camera" and payload:
        result["device_status"] = payload.get("status")
        result["device_resolution"] = payload.get("resolution")
        result["device_fps"] = payload.get("fps")
    return result


def diagnostics(cfg: dict, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """Probe both ESP32 devices in parallel and describe the local network."""
    cam = cfg.get("camera", {}) or {}
    son = cfg.get("sonar", {}) or {}
    started = time.perf_counter()
    jobs = {
        "camera": (cam.get("host", ""), int(cam.get("port", 81)), cam.get("health_path", "/health")),
        "sonar": (son.get("host", ""), int(son.get("port", 80)), son.get("health_path", "/health")),
    }
    results = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        futs = {}
        for kind, (h, p, path) in jobs.items():
            if not h:
                results[kind] = classify_probe(
                    {"device": kind, "host": "", "port": p, "path": path, "reachable": False,
                     "error": "no address configured", "checked_at": time.time(),
                     "payload": None, "latency_ms": None, "ip": ""}, kind)
            else:
                futs[ex.submit(probe, h, p, path, timeout, kind)] = kind
        for fut in concurrent.futures.as_completed(futs):
            kind = futs[fut]
            try:
                results[kind] = classify_probe(fut.result(), kind)
            except Exception as e:  # noqa
                results[kind] = {"device": kind, "reachable": False, "error": str(e)}
    ips = local_addresses()
    return {
        "checked_at": time.time(),
        "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 1),
        "local_ip": ips[0] if ips else "",
        "local_addresses": ips,
        "camera": results.get("camera", {}),
        "sonar": results.get("sonar", {}),
        "notes": [
            "A mobile hotspot may isolate clients: if the laptop cannot reach a device, "
            "check that client isolation / AP isolation is off.",
            "Both ESP32 devices must be on the same hotspot as this laptop.",
        ],
    }


def local_addresses() -> list:
    """Best-effort IPv4 addresses of this laptop, without sending any packet."""
    out = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            out.append(s.getsockname()[0])
        finally:
            s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in out and not ip.startswith("127."):
                out.append(ip)
    except OSError:
        pass
    return out


def local_ip() -> str:
    ips = local_addresses()
    return ips[0] if ips else ""


def _subnet_hosts(ip: str) -> list:
    """All host addresses of the /24 containing `ip` (bounded scan)."""
    parts = ip.split(".")
    if len(parts) != 4:
        return []
    try:
        prefix = ".".join(str(int(p)) for p in parts[:3])
    except ValueError:
        return []
    return [f"{prefix}.{i}" for i in range(1, MAX_SCAN_HOSTS + 1) if f"{prefix}.{i}" != ip]


def discover(cfg: dict, timeout: float = 0.6, scan_subnet: bool = True) -> list:
    """Find AURORA devices on the hotspot.

    Configured addresses are probed first (fast, authoritative). With
    `scan_subnet`, the local /24 is then scanned on the two firmware ports;
    only replies that identify themselves as AURORA_CAM / AURORA_SONAR are
    returned, so a random router page is not reported as a camera.
    """
    cam = cfg.get("camera", {}) or {}
    son = cfg.get("sonar", {}) or {}
    found = {}

    def add(kind, res):
        if res.get("reachable") and res.get("recognised"):
            key = (kind, res.get("ip") or res.get("host"))
            found[key] = {"device": kind, "name": res.get("payload", {}).get("device"),
                          "host": res.get("host"), "ip": res.get("ip"),
                          "port": res.get("port"), "latency_ms": res.get("latency_ms"),
                          "configured": True}

    jobs = []
    if cam.get("host"):
        jobs.append(("camera", cam.get("host"), int(cam.get("port", 81)), cam.get("health_path", "/health")))
    if son.get("host"):
        jobs.append(("sonar", son.get("host"), int(son.get("port", 80)), son.get("health_path", "/health")))

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        for kind, host, port, path in jobs:
            res = classify_probe(probe(host, port, path, timeout, kind), kind)
            add(kind, res)
        if scan_subnet:
            ip = local_ip()
            hosts = _subnet_hosts(ip)
            tasks = {}
            for h in hosts:
                tasks[ex.submit(probe, h, int(cam.get("port", 81)),
                                cam.get("health_path", "/health"), timeout, "camera")] = ("camera", h)
                tasks[ex.submit(probe, h, int(son.get("port", 80)),
                                son.get("health_path", "/health"), timeout, "sonar")] = ("sonar", h)
            for fut in concurrent.futures.as_completed(tasks):
                kind, h = tasks[fut]
                try:
                    res = classify_probe(fut.result(), kind)
                except Exception:  # noqa
                    continue
                if res.get("recognised"):
                    key = (kind, res.get("ip") or h)
                    if key not in found:
                        entry = {"device": kind,
                                 "name": res.get("payload", {}).get("device"),
                                 "host": h, "ip": res.get("ip"), "port": res.get("port"),
                                 "latency_ms": res.get("latency_ms"), "configured": False}
                        found[key] = entry
    return sorted(found.values(), key=lambda d: (d["device"], d.get("ip") or ""))
