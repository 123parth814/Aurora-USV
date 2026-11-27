# AURORA
### TRINETRA FOUNDATION
### AUTONOMOUS SURVEILLANCE & MONITORING SYSTEM

AURORA V1 is an Unmanned Surface Vehicle (USV) monitoring station that runs on a
Windows laptop and works with real ESP32 hardware over Wi-Fi:

- **ESP32-CAM (AI Thinker + OV2640)** → wireless MJPEG video
- **ESP32 DevKit V1 + HC-SR04** → wireless distance monitoring
- **Laptop** → AI inference (YOLO11n), SQLite history, alerts, evidence, console

The laptop needs **no USB connection** to either board during operation. The phone
hotspot is only the access point; it never processes or stores video.

---

## Status: what is real, what needs your hardware

| Area | Status |
|---|---|
| Live MJPEG ingestion (ESP32-CAM / any MJPEG URL) | implemented, tested against a local MJPEG server |
| Person detection with YOLO11n | implemented, tested with the real model |
| Sonar polling, filtering, bands, reconnect, demo mode | implemented, tested against a simulated endpoint |
| SQLite event timeline and evidence index | implemented, tested |
| Device diagnostics, mDNS resolution, LAN discovery | implemented, tested with local HTTP endpoints |
| Categorised evidence (human / firearm / system / clips) | implemented, tested |
| Dedicated firearm model slot | implemented; **weights are not included** — reports UNAVAILABLE until you supply validated weights |
| ESP32-CAM + sonar firmware | complete source in `firmware/`; **not flashed on this machine** (no toolchain/hardware) |
| Real hardware end-to-end run | **not performed** — use the checklist in [DEVICE_SETUP.md](DEVICE_SETUP.md) §10 |

AURORA does not fabricate sensor data, does not substitute a general model for a
firearm detector, and does not hide a disconnected device behind a stale number.

---

## Quick start

**Double-click `Launch_AURORA.bat`.**

- First run only (internet needed, ~5–10 min): creates `.venv`, installs CPU-only
  PyTorch + libraries, downloads YOLO11n weights.
- Later runs start in seconds and work offline.
- The launcher waits until `/api/status` answers, then opens
  `http://127.0.0.1:8765/`.
- Keep the "AURORA backend" window open. Dashboard **Exit** stops AURORA.

Requires Python 3.10–3.13. If missing, the launcher offers `winget install`.

Manual start: `.venv\Scripts\python.exe aurora.py` (or `--no-browser`, `--port`).

---

## The console

```
┌──────────── TRINETRA FOUNDATION · AURORA · date/time · devices online ────────────┐
│ DEVICES            │                LIVE VIDEO                │      SONAR        │
│ ESP32-CAM          │  AI boxes · HUMAN / POSSIBLE FIREARM      │  circular gauge   │
│ ESP32 DEVKIT V1    │  rotate · AI/ORIGINAL · full-screen       │  cm + zone        │
│ AI ENGINE          │                                           │  history graph    │
│ Threat monitor     │  Source · Model · Persons · FPS · ms      │  thresholds       │
│ Controls           │                                           │  sensor health    │
│ Video source       │                                           │  Evidence         │
├───────────────────────────────────────────────────────────────────────────────────┤
│ EVENT TIMELINE  All · Detections · Sensor · Critical                              │
└───────────────────────────────────────────────────────────────────────────────────┘
```

- **Top bar** — organisation/system identity, date and time, source mode, DEMO
  badge, connected device count, settings pages, full-screen, sound, Exit.
- **Left** — camera / sonar / AI device cards with IP, stream state, FPS,
  heartbeat and inference latency; gun-threat monitor; controls; source chooser
  (ESP32-CAM, webcam, any MJPEG URL, video file).
- **Centre** — the live feed (largest element). Rotation in 90° steps is applied
  **before** inference so boxes stay aligned. AI-annotated ↔ original video
  toggle. Full-screen. Alerts appear in the side column, never over the video.
- **Right** — sonar gauge, live cm, configurable bands, distance history,
  sensor health, last measurement, round-trip latency, DEMO label.
- **Bottom** — persistent event timeline from SQLite: time, event, source,
  severity, description, confidence, with severity filters.

### Modes

| Mode | Meaning |
|---|---|
| **LIVE** | Real hardware / camera source. Sonar readings come from the ESP32. |
| **PLAYBACK / DEMO** | A video file is playing. Clearly labelled on the feed. |
| **DEMO MODE** | Sonar is **simulated**, badge and `simulated: true` on every sample. Never mixed into a live feed. |

---

## Devices and network

- **Devices** (`/devices`) — camera host/port/paths, sonar host/port/paths, poll
  interval, timeout, three configurable distance bands, mode, dedicated firearm
  model path and confidence, evidence retention, DEMO switch.
- **Network** (`/network`) — parallel health checks with response time, resolved
  IP, device identity, exact network error, local addresses, LAN discovery
  (configured addresses first, then a bounded /24 scan on the two firmware
  ports). Only endpoints identifying as `AURORA_CAM` / `AURORA_SONAR` are listed.

Reconnection: the camera stream retries with 1/2/4…10 s backoff; the sonar retries
with 1/2/4…8 s backoff; health checks time out at 2.5 s by default. Configured
addresses are re-resolved, so a hotspot that changes DHCP leases is survivable
(mDNS `.local` names are used when Windows can resolve them; otherwise use the
IP or a DHCP reservation).

Full wiring, power, hotspot and standalone procedure:
**[DEVICE_SETUP.md](DEVICE_SETUP.md)** · Firmware notes:
**[firmware/README.md](firmware/README.md)**.

---

## AI engine

1. **Human detection** — YOLO11n (COCO `person`), CPU, configurable confidence,
   bounding boxes with confidence, count, event log, snapshot evidence.
2. **Possible weapon aimed at the camera** — the existing two-stage pose pipeline
   (aim geometry + wrist-region barrel signature) with a single sensitivity slider
   (Strict / Balanced / Sensitive). Its wording is deliberately *POSSIBLE*: it is
   a heuristic, not weapon recognition, and requires operator verification.
3. **Dedicated firearm model** — optional, configurable path. Real firearm
   detection needs separately trained and validated weights; AURORA loads them
   when present, rejects models without firearm classes, and otherwise reports
   `UNAVAILABLE`. It never relabels a person box as a weapon.

Performance controls: confidence threshold, inference size, frame skipping (the
firearm model runs every third processed frame), pose inference on its own worker
thread so it never stalls the video, CPU load (optional `psutil`) and per-model
latency on cards and API. Inference runs on CPU by default; a CUDA build of
PyTorch is used automatically when it is installed.

Labels: `HUMAN DETECTED`, `OBJECT DETECTED`, `POTENTIAL FIREARM DETECTION`,
`REQUIRES OPERATOR VERIFICATION`. Ordinary human detection is never a critical
alert.

---

## Sonar

- Polls the firmware's JSON endpoint, validates number, range and `status`
  (`ACTIVE` / `INVALID` / `UNAVAILABLE`), applies a 5-sample median filter.
- Bands are configurable and validated (`critical < warning < caution`):
  default **> 200 NORMAL · 100–200 CAUTION · 50–100 WARNING · < 50 CRITICAL**.
- Alerts are edge-triggered on band changes; warning = yellow, critical = red.
- A device that stops answering makes the panel show the **last successful
  reading with its age**, marked STALE/OFFLINE — never as live.
- DEMO mode generates a labelled random walk for demonstrations, with occasional
  close passes to exercise the bands.
- The HC-SR04 is an **air** rangefinder. AURORA never draws sonar imagery and
  never claims to detect submerged objects.

---

## Alerts and evidence

Severity model: green normal, yellow sensor warning, orange detection requiring
verification, red critical/failure. Notifications live in the right column, can be
muted, and never cover the camera feed. The klaxon follows the confirmed
*possible-weapon* alert only; ordinary person detection gets a soft ping.
**Acknowledge** silences the side notification and siren for the current alert
level; the detection stays visible on the video border and threat panel, and a
new or escalated alert requires a new acknowledgement.

Evidence is filed by category:

```
evidence/
  human_detections/     human_<date>_<time>.jpg + .mp4/.avi + .json
  firearm_detections/   firearm_... (heuristic or model detection)
  system_alerts/        alert_...   (critical system/network events)
  event_clips/          reserved for manual clip exports
```

Legacy `evidence/threat_*` files from earlier versions remain readable. Each
capture includes a JPEG, a short clip (3 s pre-roll + 6 s post-roll, written on a
background thread) and a JSON sidecar. `/evidence-browser` lists, previews,
filters, exports and applies retention (age and total size caps; purge runs at
startup, every 6 hours and on demand). A clip is only reported when the file
actually exists.

---

## Project layout

```
aurora/
  config.py  paths.py  main.py  server.py  engine.py  mjpeg.py  detector.py
  sonar.py        # sonar manager: polling, bands, demo, reconnect
  devices.py      # probing, mDNS resolution, LAN discovery, diagnostics
  db.py           # SQLite events + evidence index
  firearm.py      # optional dedicated firearm model
  evidence.py     # captures, categories, retention
  static/         # dashboard, devices, network, evidence pages (vanilla JS)
firmware/
  esp32_cam/esp32_cam.ino
  esp32_sonar/esp32_sonar.ino
models/           # YOLO weights + firearm model notes
tests/            # pytest suite (real models where available)
config.json       # live settings (no Wi-Fi credentials)
data/aurora.db    # event history (created at startup)
evidence/         # categorised captures
logs/aurora.log   # diagnostics
Launch_AURORA.bat
DEVICE_SETUP.md
```

## HTTP API (localhost only)

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/status` | full console snapshot (camera, sonar, firearm, AI, alert) |
| GET | `/api/stream` | SSE: threat/sonar/evidence/firearm events |
| GET | `/api/timeline` | SQLite events (`limit`, `severity`, `type`, `since`) |
| GET/POST | `/api/sonar`, `/api/sonar/config` | sonar state / validated settings |
| POST | `/api/demo`, `/api/sonar/demo` | DEMO MODE |
| GET/POST | `/api/camera`, `/api/camera/config`, `/api/camera/connect` | camera addressing + stream |
| GET | `/api/network/diagnostics` | parallel link check |
| POST | `/api/devices/test`, `/api/devices/discover` | single-device test / LAN scan |
| GET/POST | `/api/firearm` | dedicated model status/settings |
| GET | `/api/evidence`, `/api/evidence/summary` | categorised evidence |
| POST | `/api/evidence/purge` | retention |
| POST | `/api/settings` | confidence, detection, pose, overlay, demo, evidence |
| GET | `/video_feed`, `/api/snapshot.jpg` | annotated MJPEG / still |

## Configuration

`config.json` is created/merged on start; new keys are added automatically. It
holds addressing, thresholds, AI settings and retention — **never** Wi-Fi
credentials. Addressing examples in docs are placeholders; the real values are
entered by the operator.

### Why Flask + vanilla JS instead of FastAPI + React

The repository already contained a working, tested Flask/OpenCV/YOLO engine and a
no-build dashboard. Replacing that stack would have rewritten working code with
no functional gain and would require `npm` at build time. The requirement allows a
justified alternative; AURORA keeps the proven backend, adds the device layer, and
uses dependency-free HTML/CSS/JS so the console runs offline on Windows without a
build step. Charts and the gauge are drawn with canvas/SVG.

## Tests

```
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.venv\Scripts\python.exe -m pytest tests
```

The suite covers the alert state machine, the real YOLO models, evidence writing,
config/MJPEG handling, the dashboard API, and the new sonar/database/device
modules. Hardware-in-the-loop tests require the ESP32 boards and are listed as a
manual checklist instead.

## Troubleshooting

- **Launcher: setup failed** — check internet/antivirus, delete `.venv`, retry.
- **Port in use** — change `"port"` in `config.json`.
- **Model failed** — banner shows the reason; *Retry model*, or copy
  `yolo11n.pt` into `models/`.
- **Camera unreachable** — test `http://<ip>:81/health` in a browser; check the
  hotspot and camera power (see DEVICE_SETUP §11).
- **Sonar offline** — test `http://<ip>/distance`; the IP may have changed after a
  hotspot restart. Re-enter it in Devices.
- **Slow inference** — lower `inference_size` to 480, reduce camera FPS/resolution,
  or switch the firearm model off.
- Logs: `logs/aurora.log`.

## Security

Local-only binding (`127.0.0.1`), validated device payloads, no credentials in the
frontend/config, text-only DOM rendering, evidence retention. Do not expose the
port publicly; there is no login by design.

## Known limitations (read before a demo)

- **Firmware is untested on hardware here.** Both sketches are complete, but no
  ESP32 toolchain or board was available on this machine, so they were not
  compiled or flashed. Run the acceptance checklist in DEVICE_SETUP.md §10.
- **No firearm weights are bundled.** Dedicated firearm detection stays
  `UNAVAILABLE` until validated weights are supplied; the pose pipeline remains a
  heuristic labelled *possible weapon*.
- **No persistent person identities.** People are detected and counted per frame;
  there is no re-identification or track ID across frames.
- **Inference cadence follows the source.** Camera resolution and FPS (set on the
  firmware with `/config`, or by choosing a lower-resolution source) bound the
  inference rate; the heavier firearm model is frame-skipped. There is no
  independent inference-FPS throttle, because encoding and detection share the
  frame loop.
- **One camera, one sonar, local only.** AURORA binds to `127.0.0.1`; multi-camera
  support and remote access are deliberately out of scope.
- The HC-SR04 is an air rangefinder, not imaging sonar, and is not waterproof.

## Credits

Original AURORA-USV concept and dashboard by **Parth & Samiksha**. AURORA V1
hardware integration, device diagnostics, sonar monitoring, SQLite timeline and
evidence system for TRINETRA FOUNDATION.

Stack: Python 3 · Flask · OpenCV · Ultralytics YOLO11n / YOLO11n-pose · SQLite ·
ESP32 Arduino · HTML/CSS/JS. YOLO models are AGPL-3.0.
