/*
 * AURORA - TRINETRA FOUNDATION
 * ESP32-CAM (AI Thinker) wireless MJPEG camera
 * ---------------------------------------------------------------
 * Hardware
 *   ESP32-CAM AI Thinker module on an ESP32-CAM-MB carrier board
 *   OV2640 camera, regulated 5 V / 1 A (2 A preferred) supply
 *
 * Endpoints (HTTP, port 81)
 *   GET /stream                     MJPEG stream (multipart/x-mixed-replace)
 *   GET /health                     JSON health, IP, resolution, measured FPS
 *   GET /config?framesize=vga&fps=12 runtime resolution / frame-rate change
 *   GET /                           small status page with the live image
 *
 * Wi-Fi
 *   Connects to AURORA_NETWORK (2.4 GHz only), reconnects with backoff,
 *   announces itself as aurora-cam.local over mDNS and prints its IP on
 *   Serial. No USB cable is needed once this sketch is uploaded and the
 *   board is powered from the boat supply.
 *
 * Arduino IDE settings
 *   Board: "AI Thinker ESP32-CAM"   (or ESP32 Dev Module + AI Thinker pins)
 *   Partition Scheme: "Huge APP (3MB No OTA/1MB SPIFFS)"
 *   PSRAM: Enabled
 *   Upload speed: 115200
 */

#include "esp_camera.h"
#include <WiFi.h>
#include <ESPmDNS.h>
#include "esp_http_server.h"
#include <Preferences.h>

// ---------------------------------------------------------------- configuration
// Change these two lines to the hotspot you use. The password never leaves the
// firmware: AURORA's dashboard and config files never contain Wi-Fi credentials.
#define WIFI_SSID       "AURORA_NETWORK"
#define WIFI_PASSWORD   "CHANGE_ME"

// Optional fixed address. Most phone hotspots hand out DHCP addresses that
// change after a restart; either reserve one in the hotspot or set USE_STATIC_IP
// to 1 and fill in the four addresses below.
#define USE_STATIC_IP   0
IPAddress STATIC_IP(192, 168, 43, 50);
IPAddress GATEWAY  (192, 168, 43, 1);
IPAddress SUBNET   (255, 255, 255, 0);
IPAddress DNS1     (8, 8, 8, 8);

#define HOSTNAME        "aurora-cam"
#define STREAM_PORT     81
#define DEFAULT_FPS     12
#define JPEG_QUALITY    12
#define WIFI_LED_PIN    4          // flash LED on the AI Thinker board (active LOW)

// AI Thinker ESP32-CAM camera pins
#define PWDN_GPIO_NUM   32
#define RESET_GPIO_NUM  -1
#define XCLK_GPIO_NUM    0
#define SIOD_GPIO_NUM   26
#define SIOC_GPIO_NUM   27
#define Y9_GPIO_NUM     35
#define Y8_GPIO_NUM     34
#define Y7_GPIO_NUM     39
#define Y6_GPIO_NUM     36
#define Y5_GPIO_NUM     21
#define Y4_GPIO_NUM     19
#define Y3_GPIO_NUM     18
#define Y2_GPIO_NUM      5
#define VSYNC_GPIO_NUM  25
#define HREF_GPIO_NUM   23
#define PCLK_GPIO_NUM   22

// ---------------------------------------------------------------- state
static httpd_handle_t server = NULL;
static volatile bool camera_ok = false;
static volatile uint32_t frames_sent = 0;
static volatile uint32_t stream_errors = 0;
static volatile uint32_t camera_restarts = 0;
static uint32_t last_frame_ms = 0;
static uint32_t last_camera_attempt = 0;
static uint32_t fps_window_start = 0;
static uint32_t fps_window_frames = 0;
static float measured_fps = 0.0f;
static uint8_t target_fps = DEFAULT_FPS;
static framesize_t frame_size = FRAMESIZE_VGA;
static Preferences prefs;
static uint32_t wifi_attempts = 0;
static bool mdns_started = false;

// ---------------------------------------------------------------- helpers
static const char *frameSizeName(framesize_t fs) {
  switch (fs) {
    case FRAMESIZE_QQVGA: return "QQVGA 160x120";
    case FRAMESIZE_QVGA:  return "QVGA 320x240";
    case FRAMESIZE_CIF:   return "CIF 400x296";
    case FRAMESIZE_VGA:   return "VGA 640x480";
    case FRAMESIZE_SVGA:  return "SVGA 800x600";
    case FRAMESIZE_XGA:   return "XGA 1024x768";
    case FRAMESIZE_HD:    return "HD 1280x720";
    case FRAMESIZE_SXGA:  return "SXGA 1280x1024";
    case FRAMESIZE_UXGA:  return "UXGA 1600x1200";
    default:              return "custom";
  }
}

static void frameDimensions(framesize_t fs, int *w, int *h) {
  switch (fs) {
    case FRAMESIZE_QQVGA: *w = 160;  *h = 120;  break;
    case FRAMESIZE_QVGA:  *w = 320;  *h = 240;  break;
    case FRAMESIZE_CIF:   *w = 400;  *h = 296;  break;
    case FRAMESIZE_VGA:   *w = 640;  *h = 480;  break;
    case FRAMESIZE_SVGA:  *w = 800;  *h = 600;  break;
    case FRAMESIZE_XGA:   *w = 1024; *h = 768;  break;
    case FRAMESIZE_HD:    *w = 1280; *h = 720;  break;
    case FRAMESIZE_SXGA:  *w = 1280; *h = 1024; break;
    case FRAMESIZE_UXGA:  *w = 1600; *h = 1200; break;
    default:              *w = 0;    *h = 0;     break;
  }
}

static framesize_t parseFrameSize(const String &s, bool *ok) {
  *ok = true;
  if (s == "qqvga") return FRAMESIZE_QQVGA;
  if (s == "qvga")  return FRAMESIZE_QVGA;
  if (s == "cif")   return FRAMESIZE_CIF;
  if (s == "vga")   return FRAMESIZE_VGA;
  if (s == "svga")  return FRAMESIZE_SVGA;
  if (s == "xga")   return FRAMESIZE_XGA;
  if (s == "hd")    return FRAMESIZE_HD;
  if (s == "sxga")  return FRAMESIZE_SXGA;
  if (s == "uxga")  return FRAMESIZE_UXGA;
  *ok = false;
  return frame_size;
}

static void ledBlink(uint8_t times, uint16_t on_ms = 60) {
  for (uint8_t i = 0; i < times; i++) {
    digitalWrite(WIFI_LED_PIN, LOW);
    delay(on_ms);
    digitalWrite(WIFI_LED_PIN, HIGH);
    delay(on_ms);
  }
}

static float currentFps() {
  uint32_t now = millis();
  if (now - fps_window_start >= 1000) {
    float f = (fps_window_frames * 1000.0f) / (now - fps_window_start);
    measured_fps = (measured_fps == 0.0f) ? f : (measured_fps * 0.6f + f * 0.4f);
    fps_window_start = now;
    fps_window_frames = 0;
  }
  return measured_fps;
}

static String ipString() {
  if (WiFi.status() == WL_CONNECTED) return WiFi.localIP().toString();
  return String("0.0.0.0");
}

// ---------------------------------------------------------------- camera
static bool initCamera() {
  camera_config_t config;
  config.ledc_channel = LEDC_CHANNEL_0;
  config.ledc_timer = LEDC_TIMER_0;
  config.pin_d0 = Y2_GPIO_NUM;
  config.pin_d1 = Y3_GPIO_NUM;
  config.pin_d2 = Y4_GPIO_NUM;
  config.pin_d3 = Y5_GPIO_NUM;
  config.pin_d4 = Y6_GPIO_NUM;
  config.pin_d5 = Y7_GPIO_NUM;
  config.pin_d6 = Y8_GPIO_NUM;
  config.pin_d7 = Y9_GPIO_NUM;
  config.pin_xclk = XCLK_GPIO_NUM;
  config.pin_pclk = PCLK_GPIO_NUM;
  config.pin_vsync = VSYNC_GPIO_NUM;
  config.pin_href = HREF_GPIO_NUM;
  config.pin_sccb_sda = SIOD_GPIO_NUM;
  config.pin_sccb_scl = SIOC_GPIO_NUM;
  config.pin_pwdn = PWDN_GPIO_NUM;
  config.pin_reset = RESET_GPIO_NUM;
  config.xclk_freq_hz = 20000000;
  config.pixel_format = PIXFORMAT_JPEG;
  config.grab_mode = CAMERA_GRAB_LATEST;
  config.fb_location = CAMERA_FB_IN_PSRAM;

  if (psramFound()) {
    config.frame_size = frame_size;
    config.jpeg_quality = JPEG_QUALITY;
    config.fb_count = 2;
  } else {
    // Without PSRAM only a small frame fits; the stream still works.
    config.frame_size = FRAMESIZE_QVGA;
    config.jpeg_quality = 15;
    config.fb_count = 1;
    config.fb_location = CAMERA_FB_IN_DRAM;
    Serial.println("[camera] no PSRAM detected - limiting to QVGA");
  }

  esp_err_t err = esp_camera_init(&config);
  if (err != ESP_OK) {
    Serial.printf("[camera] init failed (0x%x)\n", err);
    camera_ok = false;
    return false;
  }
  sensor_t *s = esp_camera_sensor_get();
  if (s != NULL) {
    s->set_framesize(s, frame_size);
    s->set_quality(s, JPEG_QUALITY);
    s->set_brightness(s, 0);
    s->set_saturation(s, 0);
    s->set_whitebal(s, 1);
    s->set_gain_ctrl(s, 1);
    s->set_exposure_ctrl(s, 1);
    s->set_hmirror(s, 0);
    s->set_vflip(s, 0);
  }
  camera_ok = true;
  Serial.printf("[camera] ready: %s\n", frameSizeName(frame_size));
  return true;
}

static void recoverCamera() {
  // Camera initialisation can fail after a brown-out or a loose ribbon. Take
  // the sensor down and bring it back instead of waiting for a reboot.
  camera_ok = false;
  esp_camera_deinit();
  delay(500);
  camera_restarts++;
  if (initCamera()) {
    Serial.println("[camera] recovered");
    ledBlink(2, 40);
  } else {
    Serial.println("[camera] still unavailable, will retry");
  }
}

// ---------------------------------------------------------------- HTTP handlers
static esp_err_t healthHandler(httpd_req_t *req) {
  char buf[640];
  int width = 0, height = 0;
  frameDimensions(frame_size, &width, &height);
  snprintf(buf, sizeof(buf),
           "{\"device\":\"AURORA_CAM\",\"status\":\"%s\",\"camera_ok\":%s,"
           "\"ip\":\"%s\",\"hostname\":\"%s.local\",\"rssi\":%d,"
           "\"resolution\":\"%s\",\"width\":%d,\"height\":%d,"
           "\"fps\":%.1f,\"target_fps\":%u,\"quality\":%u,"
           "\"uptime_s\":%lu,\"frames\":%lu,\"stream_errors\":%lu,\"camera_restarts\":%lu,"
           "\"free_heap\":%u}",
           camera_ok ? "ACTIVE" : "CAMERA_UNAVAILABLE",
           camera_ok ? "true" : "false", ipString().c_str(), HOSTNAME,
           WiFi.status() == WL_CONNECTED ? WiFi.RSSI() : 0,
           frameSizeName(frame_size), width, height,
           currentFps(), target_fps, JPEG_QUALITY,
           (unsigned long)(millis() / 1000), (unsigned long)frames_sent,
           (unsigned long)stream_errors, (unsigned long)camera_restarts, ESP.getFreeHeap());
  httpd_resp_set_type(req, "application/json");
  httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  return httpd_resp_send(req, buf, HTTPD_RESP_USE_STRLEN);
}

static esp_err_t streamHandler(httpd_req_t *req) {
  if (!camera_ok) {
    httpd_resp_set_status(req, "503 Service Unavailable");
    httpd_resp_set_type(req, "text/plain");
    return httpd_resp_send(req,
        "AURORA_CAM: camera unavailable (OV2640 not responding). "
        "Check the ribbon connector and the 5V supply, then reboot.",
        HTTPD_RESP_USE_STRLEN);
  }
  httpd_resp_set_type(req, "multipart/x-mixed-replace; boundary=frame");
  httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  httpd_resp_set_hdr(req, "Connection", "close");

  char part[96];
  uint32_t failures = 0;
  while (true) {
    if (!camera_ok) break;
    uint32_t period = target_fps > 0 ? 1000u / target_fps : 0;
    if (period && millis() - last_frame_ms < period) {
      vTaskDelay(pdMS_TO_TICKS(2));
      continue;
    }
    camera_fb_t *fb = esp_camera_fb_get();
    if (!fb) {
      failures++;
      stream_errors++;
      vTaskDelay(pdMS_TO_TICKS(60));
      // Recovery is driven from loop() only: two tasks calling
      // esp_camera_deinit()/init() at once would fight over the sensor.
      continue;
    }
    failures = 0;
    last_frame_ms = millis();
    frames_sent++;
    fps_window_frames++;
    size_t hlen = snprintf(part, sizeof(part),
                           "--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %u\r\n\r\n",
                           (unsigned)fb->len);
    esp_err_t r = httpd_resp_send_chunk(req, part, hlen);
    if (r == ESP_OK) r = httpd_resp_send_chunk(req, (const char *)fb->buf, fb->len);
    if (r == ESP_OK) r = httpd_resp_send_chunk(req, "\r\n", 2);
    esp_camera_fb_return(fb);
    if (r != ESP_OK) break;      // browser closed the stream: normal exit
  }
  return ESP_OK;
}

static esp_err_t configHandler(httpd_req_t *req) {
  char query[160];
  char value[24];
  String changed = "";
  if (httpd_req_get_url_query_str(req, query, sizeof(query)) == ESP_OK) {
    if (httpd_query_key_value(query, "framesize", value, sizeof(value)) == ESP_OK) {
      bool ok = false;
      framesize_t fs = parseFrameSize(String(value), &ok);
      if (ok) {
        frame_size = fs;
        sensor_t *s = esp_camera_sensor_get();
        if (s != NULL) s->set_framesize(s, fs);
        prefs.putUChar("framesize", (uint8_t)fs);
        changed += String("framesize=") + value + " ";
      } else {
        httpd_resp_set_status(req, "400 Bad Request");
        return httpd_resp_send(req, "{\"ok\":false,\"error\":\"unknown framesize\"}",
                               HTTPD_RESP_USE_STRLEN);
      }
    }
    if (httpd_query_key_value(query, "fps", value, sizeof(value)) == ESP_OK) {
      int fps = atoi(value);
      if (fps >= 1 && fps <= 30) {
        target_fps = (uint8_t)fps;
        prefs.putUChar("fps", target_fps);
        changed += String("fps=") + value + " ";
      } else {
        httpd_resp_set_status(req, "400 Bad Request");
        return httpd_resp_send(req, "{\"ok\":false,\"error\":\"fps must be 1-30\"}",
                               HTTPD_RESP_USE_STRLEN);
      }
    }
  }
  char buf[220];
  snprintf(buf, sizeof(buf),
           "{\"device\":\"AURORA_CAM\",\"ok\":true,\"changed\":\"%s\","
           "\"resolution\":\"%s\",\"target_fps\":%u}",
           changed.c_str(), frameSizeName(frame_size), target_fps);
  httpd_resp_set_type(req, "application/json");
  return httpd_resp_send(req, buf, HTTPD_RESP_USE_STRLEN);
}

static esp_err_t indexHandler(httpd_req_t *req) {
  String html =
      "<!doctype html><meta charset=utf-8><title>AURORA-CAM</title>"
      "<body style='background:#0d1118;color:#d7e0ee;font:14px system-ui;padding:20px'>"
      "<h1 style='letter-spacing:.2em'>AURORA-CAM</h1>"
      "<p>AUTONOMOUS SURVEILLANCE &amp; MONITORING SYSTEM - TRINETRA FOUNDATION</p>"
      "<p>IP: <b>" + ipString() + "</b> &nbsp; resolution: " + frameSizeName(frame_size) +
      " &nbsp; fps: " + String(target_fps) + "</p>"
      "<img src='/stream' style='max-width:100%;border:1px solid #26364c;border-radius:8px'>"
      "<p><a style='color:#8fc1ff' href='/health'>/health</a></p></body>";
  httpd_resp_set_type(req, "text/html");
  return httpd_resp_send(req, html.c_str(), html.length());
}

static void startServer() {
  if (server != NULL) return;
  httpd_config_t config = HTTPD_DEFAULT_CONFIG();
  config.server_port = STREAM_PORT;
  config.ctrl_port = STREAM_PORT + 1;
  config.max_uri_handlers = 8;
  config.lru_purge_enable = true;
  if (httpd_start(&server, &config) != ESP_OK) {
    Serial.println("[http] server start failed");
    server = NULL;
    return;
  }
  httpd_uri_t health = {"/health", HTTP_GET, healthHandler, NULL};
  httpd_uri_t stream = {"/stream", HTTP_GET, streamHandler, NULL};
  httpd_uri_t conf = {"/config", HTTP_GET, configHandler, NULL};
  httpd_uri_t index = {"/", HTTP_GET, indexHandler, NULL};
  httpd_register_uri_handler(server, &health);
  httpd_register_uri_handler(server, &stream);
  httpd_register_uri_handler(server, &conf);
  httpd_register_uri_handler(server, &index);
  Serial.printf("[http] streaming on port %d\n", STREAM_PORT);
}

// ---------------------------------------------------------------- Wi-Fi
static void connectWiFi() {
  static uint32_t last_try = 0;
  static uint32_t backoff = 2000;
  if (WiFi.status() == WL_CONNECTED) return;
  uint32_t now = millis();
  if (last_try != 0 && now - last_try < backoff) return;
  last_try = now;
  wifi_attempts++;
  Serial.printf("[wifi] connecting to %s (attempt %u)\n", WIFI_SSID, wifi_attempts);
  WiFi.disconnect(true);
  delay(100);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  backoff = backoff * 2;
  if (backoff > 30000) backoff = 30000;
}

static void onWiFiEvent(WiFiEvent_t event) {
  if (event == ARDUINO_EVENT_WIFI_STA_GOT_IP) {
    Serial.printf("[wifi] connected, IP: %s, RSSI: %d dBm\n",
                  WiFi.localIP().toString().c_str(), WiFi.RSSI());
    digitalWrite(WIFI_LED_PIN, HIGH);      // LED off = healthy link
    if (!mdns_started) {
      if (MDNS.begin(HOSTNAME)) {
        MDNS.addService("http", "tcp", STREAM_PORT);
        mdns_started = true;
        Serial.printf("[mdns] http://%s.local:%d/stream\n", HOSTNAME, STREAM_PORT);
      } else {
        Serial.println("[mdns] responder failed to start (use the IP address)");
      }
    }
    startServer();
  } else if (event == ARDUINO_EVENT_WIFI_STA_DISCONNECTED) {
    Serial.println("[wifi] disconnected - reconnecting");
    digitalWrite(WIFI_LED_PIN, LOW);       // LED on = link down
  }
}

// ---------------------------------------------------------------- setup/loop
void setup() {
  Serial.begin(115200);
  delay(300);
  Serial.println();
  Serial.println("=================================================");
  Serial.println(" TRINETRA FOUNDATION - AURORA ESP32-CAM");
  Serial.println("=================================================");

  pinMode(WIFI_LED_PIN, OUTPUT);
  digitalWrite(WIFI_LED_PIN, HIGH);

  prefs.begin("aurora-cam", false);
  uint8_t fs = prefs.getUChar("framesize", (uint8_t)FRAMESIZE_VGA);
  if (fs <= FRAMESIZE_UXGA) frame_size = (framesize_t)fs;
  target_fps = prefs.getUChar("fps", DEFAULT_FPS);
  if (target_fps < 1 || target_fps > 30) target_fps = DEFAULT_FPS;

  if (!initCamera()) {
    // keep trying in loop(); the stream endpoint reports the failure meanwhile
    camera_ok = false;
  }

  WiFi.mode(WIFI_STA);
  WiFi.setHostname(HOSTNAME);
  WiFi.onEvent(onWiFiEvent);
#if USE_STATIC_IP
  WiFi.config(STATIC_IP, GATEWAY, SUBNET, DNS1);
  Serial.println("[wifi] static IP configured");
#endif
  connectWiFi();

  fps_window_start = millis();
  Serial.println("[boot] waiting for Wi-Fi; open the stream at http://<ip>:81/stream");
}

void loop() {
  if (WiFi.status() != WL_CONNECTED) {
    connectWiFi();
    digitalWrite(WIFI_LED_PIN, (millis() / 500) % 2 ? HIGH : LOW);
  } else if (server == NULL) {
    startServer();
  }
  if (!camera_ok && millis() - last_camera_attempt > 5000) {
    last_camera_attempt = millis();
    recoverCamera();
  }
  delay(50);
}
