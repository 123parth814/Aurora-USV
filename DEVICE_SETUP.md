# AURORA — Device Setup, Wiring and Standalone Operation

**TRINETRA FOUNDATION · AURORA · AUTONOMOUS SURVEILLANCE & MONITORING SYSTEM**

This document covers the physical build: wiring, power, the phone hotspot,
flashing both ESP32 boards, first-run verification and operating AURORA without
a USB cable. The software side is in [README.md](README.md).

> **Test status, stated plainly.** The laptop software in this repository is
> tested automatically against a simulated sonar endpoint, a local MJPEG server
> and the real YOLO models. The two firmware sketches are complete and follow the
> documented protocols, but they have **not** been compiled or flashed on this
> machine (no ESP32 toolchain / hardware here). Upload both sketches and run the
> checklist in section 10 before relying on the system.

---

## 1. System architecture

```
   ESP32-CAM (AI Thinker)                       ESP32 DevKit V1
   OV2640 camera                                HC-SR04 ultrasonic
   MJPEG :81/stream, JSON :81/health            JSON :80/distance, :80/health
            \                                          /
             \        phone hotspot (2.4 GHz)          /
              \______  AURORA_NETWORK  _______________/
                             |
                    Windows laptop (127.0.0.1:8765)
              Flask backend · YOLO11n · SQLite · dashboard
              -> video, AI boxes, distance, alerts, evidence
```

The phone is only the access point. It does not record, process or store video.
The laptop needs no USB connection to either board during operation.

---

## 2. Bill of materials

| Item | Notes |
|---|---|
| ESP32-CAM AI Thinker + OV2640 | With the ESP32-CAM-MB carrier for flashing |
| ESP32 DevKit V1 | 30-pin ESP32-WROOM board |
| HC-SR04 | **Not waterproof** — see section 8 |
| 1 kΩ and 2 kΩ resistors | ECHO voltage divider (1 % preferred) |
| 5 V regulated supply, ≥ 1 A (2 A preferred) | Separate rails for camera and sonar recommended |
| DC-DC buck converter(s) | From the AURORA battery to regulated 5 V |
| Phone with 2.4 GHz hotspot | Android or iPhone |
| Laptop with Windows 10/11 | Runs the AURORA console |

---

## 3. Wiring

### 3.1 ESP32-CAM

The AI Thinker board has no USB connector of its own; the MB carrier provides it
for flashing and can power the board on the bench.

| ESP32-CAM | Connection |
|---|---|
| 5V | Regulated 5 V (≥ 1 A, 2 A preferred) |
| GND | Common ground with the supply |
| U0R / U0T | Only while flashing through the MB board |
| GPIO 0 | Only jumpered to GND while flashing |

No other wiring is required: the OV2640 sits on the module's FFC connector.
Do **not** power the camera from 3.3 V and do **not** feed 5 V into a 3.3 V pin.

### 3.2 ESP32 DevKit V1 + HC-SR04 (exact pins)

| HC-SR04 | ESP32 DevKit V1 |
|---|---|
| VCC | VIN / 5V |
| GND | GND |
| TRIG | **GPIO 5** |
| ECHO | **GPIO 18** through the divider below |

```
HC-SR04 ECHO ──[ 1 kΩ ]──┬── GPIO 18
                         │
                     [ 2 kΩ ]
                         │
                        GND
```

ECHO is a 5 V output. GPIO 18 is **not 5 V tolerant**. The divider gives
`5 V × 2 / (1 + 2) ≈ 3.33 V`. Never connect ECHO directly to the ESP32 — doing so
can destroy the pin.

Firmware constants: `TRIG_PIN 5`, `ECHO_PIN 18` (top of
`firmware/esp32_sonar/esp32_sonar.ino`).

### 3.3 Power and electrical noise

Recommended arrangement:

```
AURORA battery ──> DC-DC buck #1 ──> 5 V / 1-2 A ──> ESP32-CAM
               └─> DC-DC buck #2 ──> 5 V / 1 A   ──> ESP32 DevKit (VIN) ──> HC-SR04 VCC
```

- Keep a common ground between the two rails and the battery.
- Add 470–1000 µF electrolytic + 100 nF ceramic close to each 5 V input. The
  ESP32-CAM draws current spikes while the Wi-Fi radio transmits; a weak supply
  causes brown-out resets and "camera init failed" loops.
- Route the camera FFC away from the buck converter; keep the antenna end of the
  ESP32-CAM clear of metal and the battery.
- Both boards boot automatically when the boat is powered, so the sequence is:
  battery on → buck outputs 5 V → both boards connect to the hotspot → laptop
  console shows them online.

### 3.4 Enclosure

- IP65 or better box, cable glands, desiccant.
- Camera behind an optically clear window; do not cover the lens with the lid.
- Anti-vibration: foam tape or a rubber grommet mount for both boards.
- The HC-SR04 transducer must face the water/obstacle with a clear acoustic path;
  foam packing in front of it will absorb the pulse.

---

## 4. Hotspot and addressing

1. Create a **2.4 GHz** hotspot named `AURORA_NETWORK`, WPA2, with mobile data
   available if you want NTP timestamps (optional).
2. **Turn off client/AP isolation** if the phone offers the setting. Many
   hotspots block device-to-device traffic; AURORA cannot fix that from software.
3. Connect the laptop to the same hotspot.
4. Addresses change after a hotspot restart. Either:
   - reserve/DHCP-bind addresses in the phone, or
   - set `USE_STATIC_IP 1` in both sketches and edit `STATIC_IP`,
     `GATEWAY`, `SUBNET`, `DNS1` to match the hotspot subnet.
5. Both sketches announce `aurora-cam.local` / `aurora-sonar.local` over mDNS and
   print their IP on Serial at 115200 baud. mDNS is best-effort: if the name does
   not resolve on your Windows machine, use the IP.

Default addresses in this project are documentation examples only; enter your
actual addresses in **Devices** in the console. Nothing is hardcoded.

---

## 5. Flashing the ESP32-CAM

Arduino IDE (2.x):

1. Boards Manager → install **esp32 by Espressif**.
2. Tools → Board → **AI Thinker ESP32-CAM** (or ESP32 Dev Module and select the
   AI Thinker pin map — the sketch already pins it explicitly).
3. Tools → Partition Scheme → **Huge APP (3MB No OTA/1MB SPIFFS)**.
4. Tools → PSRAM → **Enabled**.
5. Edit `WIFI_SSID` / `WIFI_PASSWORD` at the top of
   `firmware/esp32_cam/esp32_cam.ino`.
6. Put the ESP32-CAM on the MB board, jumper **GPIO 0 → GND**, connect USB,
   upload at 115200.
7. Remove the GPIO 0 jumper, press RESET, open Serial Monitor (115200): the IP
   address is printed. Then unplug USB and power from the 5 V rail.

Verify from the laptop (replace the IP):

```
curl http://192.168.43.50:81/health
curl http://192.168.43.50:81/stream --output test.mjpg   # Ctrl+C to stop
```

Open `http://<cam-ip>:81/` in a browser for the camera's own status page.

Endpoints:

| Path | Purpose |
|---|---|
| `/stream` | MJPEG (`multipart/x-mixed-replace; boundary=frame`) |
| `/health` | JSON: `device`, `status`, `ip`, `rssi`, `resolution`, `fps`, counters |
| `/config?framesize=vga&fps=12` | Change resolution/frame rate (saved in NVS) |
| `/` | Status page with the live image |

Resolution names: `qqvga`, `qvga`, `cif`, `vga`, `svga`, `xga`, `hd`, `sxga`,
`uxga`. If the OV2640 fails, `/stream` answers HTTP 503 with a plain-text reason
and the firmware retries initialisation every 5 s.

---

## 6. Flashing the ESP32 DevKit V1 (sonar)

1. Tools → Board → **ESP32 Dev Module**, upload speed 115200.
2. Edit `WIFI_SSID` / `WIFI_PASSWORD`.
3. Wire the HC-SR04 as in section 3.2 (divider first, then power).
4. Upload, open Serial Monitor: TRIG/ECHO pins, IP and the first reading are
   printed.

Verify:

```
curl http://192.168.43.51/distance
curl http://192.168.43.51/health
```

Typical `/distance` response:

```json
{
  "device": "AURORA_SONAR",
  "distance_cm": 125.4,
  "last_valid_cm": 125.4,
  "status": "ACTIVE",
  "sensor": "HC-SR04",
  "timestamp": "2026-10-30T10:15:22",
  "last_measurement_ms": 48213,
  "uptime_s": 48,
  "samples": 231,
  "invalid": 3,
  "ip": "192.168.43.51"
}
```

If the sensor is unplugged or the echo is lost, `status` becomes `INVALID` and
then `UNAVAILABLE`, with `distance_cm: null`. AURORA keeps showing the last
successful reading and its timestamp, marked stale — it never presents it as
live. `timestamp` is `null` until the clock is synchronised (no internet on the
hotspot); the firmware then reports `last_measurement_ms` (uptime) instead.

---

## 7. Connecting AURORA

1. Double-click **`Launch_AURORA.bat`**; the console opens at
   `http://127.0.0.1:8765/`.
2. Open **Devices**:
   - ESP32-CAM → enter the camera IP, port 81, `/stream`, `/health` → **Test
     camera health**, then **Save & connect camera**.
   - Sonar → enter the sonar IP, port 80, paths, poll interval and thresholds →
     **Save sonar settings**, **Test /distance**.
3. **Network** → **Run diagnostics** confirms both devices, the local IP, port,
   response time and the exact error when something fails. **Discover devices on
   LAN** scans the local /24 and only reports endpoints that identify themselves
   as `AURORA_CAM` / `AURORA_SONAR`.
4. Console: the live feed, human boxes, sonar gauge, device cards and event
   timeline should all be live. The ESP32-CAM needs no USB cable from here on.

Default sonar bands (all configurable):

| Band | Distance | Meaning |
|---|---|---|
| NORMAL | > 200 cm | clear |
| CAUTION | 100–200 cm | approaching |
| WARNING | 50–100 cm | close |
| CRITICAL | < 50 cm | immediate |

---

## 8. The HC-SR04 is not imaging sonar

The HC-SR04 is an **air** ultrasonic rangefinder. It measures the distance to the
nearest reflective surface along a narrow cone and knows nothing about what that
surface is. It will not penetrate water usefully, cannot map the underwater
environment and cannot identify submerged objects. AURORA never draws a sonar
image and never claims to.

The bare HC-SR04 is also **not waterproof**. Splashes and condensation will kill
it. Rebuild or deploy it only where it stays dry (inside the hull aimed through a
dry window, or above the waterline aimed forward).

**Upgrade option:** a waterproof ultrasonic module such as the JSN-SR04T
(trigger/echo compatible, sealed transducer) or an industrial IP-rated sensor.
For JSN-SR04T, keep `TRIG 5` / `ECHO 18` (still through the divider if the module
outputs 5 V), increase `SAMPLE_INTERVAL_MS` to 300–500 ms and re-check the
maximum range/beam angle before trusting the thresholds.

Waterproofing the enclosure does not make the sensor waterproof.

---

## 9. Operating without the laptop / standalone procedure

"Standalone" here means **no USB tether**: the boards run from the boat supply
and communicate over Wi-Fi. The laptop is still the processing station.

1. Charge the boat battery; confirm both buck converters output 5.0 V.
2. Power on the boat. Both ESP32 boards boot on their own.
3. Start the hotspot (`AURORA_NETWORK`), wait for its clients to appear.
4. Start AURORA on the laptop (`Launch_AURORA.bat`). It binds to `127.0.0.1`
   only — keep the laptop on the hotspot so it can reach the devices.
5. Open **Network → Run diagnostics**; both devices should be reachable.
6. Open **Console**, confirm video, sonar and the timeline.
7. Shut down in reverse order: dashboard **Exit** → then boat power.

If the laptop sleeps or the hotspot drops, AURORA keeps retrying: camera stream
reconnects with 1/2/4…10 s backoff, sonar polls with 1/2/4…8 s backoff, and the
dashboard shows the last successful reading with its age instead of a fake live
value.

---

## 10. Hardware acceptance checklist

Run this after flashing; tick only what you actually observed.

- [ ] ESP32-CAM boots and prints an IP from the 5 V rail alone (no USB).
- [ ] `/health` on the camera returns `AURORA_CAM`, `ACTIVE`, the IP, resolution.
- [ ] `/stream` opens in the laptop browser.
- [ ] ESP32 sonar boots and prints an IP from the 5 V rail alone.
- [ ] `/distance` returns `ACTIVE` with a plausible centimetre value; moving a
      hand towards the sensor changes it.
- [ ] Removing the HC-SR04 produces `INVALID`/`UNAVAILABLE`, not a stale value.
- [ ] Laptop reaches both devices on the hotspot simultaneously.
- [ ] AURORA shows live video and live distance at the same time.
- [ ] Person detection draws boxes on the live feed.
- [ ] Unplugging either device does not crash the console; the card goes offline.
- [ ] Reconnecting the device recovers without restarting AURORA.
- [ ] Pulling the hotspot recovers automatically when it returns.
- [ ] DEMO MODE is visibly labelled and can be switched off.
- [ ] Evidence files appear in `evidence/` when a detection is captured.

---

## 11. Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| ESP32-CAM serial shows `camera init failed` | FFC ribbon loose or reversed; 5 V supply too weak; PSRAM setting; retry after reseating |
| Camera resets when Wi-Fi starts | Brown-out: bigger capacitor, separate 5 V rail, shorter/thicker wires |
| `503 camera unavailable` on `/stream` | OV2640 not responding; firmware retries every 5 s; reseat ribbon |
| No IP printed | Wrong SSID/password; 5 GHz-only hotspot; board out of range |
| Laptop cannot reach either device | Hotspot client isolation; different networks; firewall; check `Network` page |
| Camera reachable but dashboard shows stream error | Wrong stream port/path; try `http://IP:81/stream` in a browser first |
| Sonar always `INVALID` | ECHO missing: divider miswired, TRIG/ECHO swapped, sensor not powered |
| Sonar reads 0 or 400+ constantly | No echo (out of range), soft/angled target, sensor facing away |
| Distance jumps wildly | Electrical noise or reflective surfaces; add supply filtering, average longer |
| `aurora-cam.local` does not resolve | Windows mDNS limitation — use the IP address |
| Dashboard shows sonar offline | Sonar IP changed after hotspot restart; re-enter it in Devices |
| Firearm card says UNAVAILABLE | No validated weights supplied — see `models/README.md` |
| Port 8765 in use | Change `"port"` in `config.json` |
| Video freezes with AI on | CPU saturation: lower `inference_size` to 480, reduce camera FPS/resolution |

Logs: `logs/aurora.log`. Database: `data/aurora.db`.

---

## 12. Security notes

- The server binds to `127.0.0.1`; there is no remote access and no login by
  design. Do not expose it with port forwarding, a tunnel or a reverse proxy.
- Wi-Fi credentials exist only in the firmware sketches. They are never written
  to `config.json`, never sent to the browser and never logged.
- Incoming device payloads are validated (numeric ranges, status strings,
  rejection of stale/implausible readings); the dashboard only binds text with
  `textContent`.
- Evidence files stay on the laptop. Apply retention in **Devices → Evidence
  storage**; files can contain personal data, so handle and delete them
  accordingly.
