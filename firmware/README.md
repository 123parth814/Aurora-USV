# AURORA firmware

| Folder | Board | Sketch | Serves |
|---|---|---|---|
| `esp32_cam/` | ESP32-CAM AI Thinker + OV2640 | `esp32_cam.ino` | MJPEG on port 81 (`/stream`), JSON `/health`, `/config` |
| `esp32_sonar/` | ESP32 DevKit V1 + HC-SR04 | `esp32_sonar.ino` | JSON `/distance` and `/health` on port 80 |

Both sketches:

- connect to the 2.4 GHz hotspot `AURORA_NETWORK` and reconnect with exponential
  backoff after a drop;
- announce `aurora-cam.local` / `aurora-sonar.local` over mDNS (IP fallback);
- print their IP address on Serial at 115200 baud;
- keep serving while the network is down and recover automatically when it returns;
- never fabricate a reading: the camera reports `CAMERA_UNAVAILABLE` and the sonar
  reports `INVALID`/`UNAVAILABLE` instead of a stale number.

Edit `WIFI_SSID` / `WIFI_PASSWORD` (and optionally the static IP block) at the top
of each sketch before uploading.

Full wiring, power, flashing, acceptance checks and troubleshooting:
[../DEVICE_SETUP.md](../DEVICE_SETUP.md).

## Quick Arduino IDE settings

ESP32-CAM:

- Board: **AI Thinker ESP32-CAM**
- Partition: **Huge APP (3MB No OTA/1MB SPIFFS)**
- PSRAM: **Enabled**
- Flash with GPIO 0 → GND, then remove the jumper and press RESET.

ESP32 DevKit V1:

- Board: **ESP32 Dev Module**, 115200 upload speed
- HC-SR04: TRIG → GPIO 5, ECHO → 1 kΩ → GPIO 18 with 2 kΩ from GPIO 18 to GND,
  VCC → VIN (5 V), GND → GND.

## Verify from the laptop

```
curl http://<cam-ip>:81/health
curl http://<sonar-ip>/distance
```

Both must report `"device": "AURORA_CAM"` / `"device": "AURORA_SONAR"`; AURORA's
Network page uses exactly that field to recognise a device during discovery.

> These sketches have not been compiled or flashed on the development machine
> (no ESP32 toolchain/hardware available). They are written against the Arduino
> ESP32 core APIs and the documented protocols; run the acceptance checklist in
> `DEVICE_SETUP.md` §10 before field use.
