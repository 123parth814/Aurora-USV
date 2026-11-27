/*
 * AURORA - TRINETRA FOUNDATION
 * ESP32 DevKit V1 + HC-SR04 ultrasonic distance monitor
 * ---------------------------------------------------------------
 * WIRING (exact)
 *   HC-SR04 VCC  -> ESP32 VIN / 5V
 *   HC-SR04 GND  -> ESP32 GND
 *   HC-SR04 TRIG -> GPIO 5
 *   HC-SR04 ECHO -> 1 kO -> GPIO 18, and 2 kO from GPIO 18 to GND
 *
 * The ECHO pin outputs 5 V; the ESP32 GPIO is 3.3 V and is NOT 5 V tolerant.
 * The 1k/2k divider brings ECHO to about 3.3 V. Never connect ECHO directly.
 * The HC-SR04 is not waterproof - see DEVICE_SETUP.md.
 *
 * Endpoints (HTTP, port 80)
 *   GET /distance   {"device":"AURORA_SONAR","distance_cm":125.4,"status":"ACTIVE",...}
 *   GET /health     device/sensor health, IP, counters
 *
 * The sketch measures continuously, rejects out-of-range echoes, applies a
 * 5-sample median filter and serves the newest filtered value. It never
 * fabricates a reading: an invalid measurement is reported as INVALID with
 * distance_cm = null.
 *
 * Arduino IDE settings
 *   Board: "ESP32 Dev Module" (ESP32 DevKit V1)
 *   Upload speed 115200, Flash 4 MB, partition "Default 4MB with spiffs"
 */

#include <WiFi.h>
#include <ESPmDNS.h>
#include <WebServer.h>
#include <time.h>

// ---------------------------------------------------------------- configuration
#define WIFI_SSID       "AURORA_NETWORK"
#define WIFI_PASSWORD   "CHANGE_ME"

#define USE_STATIC_IP   0
IPAddress STATIC_IP(192, 168, 43, 51);
IPAddress GATEWAY  (192, 168, 43, 1);
IPAddress SUBNET   (255, 255, 255, 0);
IPAddress DNS1     (8, 8, 8, 8);

#define HOSTNAME        "aurora-sonar"
#define HTTP_PORT       80

// Exact pin assignment required by the AURORA wiring documentation
#define TRIG_PIN        5
#define ECHO_PIN        18

#define SAMPLE_INTERVAL_MS  200     // 5 measurements per second
#define ECHO_TIMEOUT_US     30000   // ~5 m round trip; beyond this = no echo
#define MIN_VALID_CM        2.0f
#define MAX_VALID_CM        400.0f  // HC-SR04 rated range
#define MEDIAN_SAMPLES      5
#define INVALID_LIMIT       5      // consecutive bad reads -> INVALID
#define UNAVAILABLE_LIMIT   15     // ...and then the sensor is treated as offline
#define STATUS_LED_PIN      2

// ---------------------------------------------------------------- state
WebServer server(HTTP_PORT);
float samples[MEDIAN_SAMPLES];
uint8_t sample_count = 0;
uint8_t sample_index = 0;
float last_valid_cm = NAN;
uint32_t last_valid_ms = 0;
uint32_t last_sample_ms = 0;
uint32_t total_samples = 0;
uint32_t invalid_samples = 0;
uint8_t consecutive_invalid = 0;
String sensor_status = "STARTING";
uint32_t wifi_attempts = 0;
bool mdns_started = false;
bool time_configured = false;

// ---------------------------------------------------------------- helpers
static float readDistanceCm() {
  digitalWrite(TRIG_PIN, LOW);
  delayMicroseconds(3);
  digitalWrite(TRIG_PIN, HIGH);
  delayMicroseconds(10);
  digitalWrite(TRIG_PIN, LOW);

  unsigned long duration = pulseIn(ECHO_PIN, HIGH, ECHO_TIMEOUT_US);
  if (duration == 0) return NAN;                     // no echo (out of range / wiring)
  float cm = duration * 0.0343f / 2.0f;
  if (cm < MIN_VALID_CM || cm > MAX_VALID_CM) return NAN;
  return cm;
}

static void pushSample(float cm) {
  samples[sample_index] = cm;
  sample_index = (sample_index + 1) % MEDIAN_SAMPLES;
  if (sample_count < MEDIAN_SAMPLES) sample_count++;
}

static float medianCm() {
  if (sample_count == 0) return NAN;
  float copy[MEDIAN_SAMPLES];
  for (uint8_t i = 0; i < sample_count; i++) copy[i] = samples[i];
  for (uint8_t i = 1; i < sample_count; i++) {         // insertion sort, 5 values
    float v = copy[i];
    int8_t j = i - 1;
    while (j >= 0 && copy[j] > v) { copy[j + 1] = copy[j]; j--; }
    copy[j + 1] = v;
  }
  return copy[sample_count / 2];
}

static String isoNow() {
  time_t now = time(nullptr);
  if (now < 1700000000) return String("null");        // clock not synced (no internet)
  struct tm tm_now;
  localtime_r(&now, &tm_now);
  char buf[32];
  strftime(buf, sizeof(buf), "\"%Y-%m-%dT%H:%M:%S\"", &tm_now);
  return String(buf);
}

static bool sensorUsable() {
  return sensor_status == "ACTIVE";
}

static String buildDistanceJson() {
  float cm = medianCm();
  String status = sensor_status;
  String distance = "null";
  if (status == "ACTIVE" && !isnan(cm)) {
    distance = String(cm, 1);
  } else if (status == "STARTING") {
    distance = "null";
  }
  String json = "{";
  json += "\"device\":\"AURORA_SONAR\",";
  json += "\"distance_cm\":" + distance + ",";
  json += "\"last_valid_cm\":" + (isnan(last_valid_cm) ? String("null") : String(last_valid_cm, 1)) + ",";
  json += "\"status\":\"" + status + "\",";
  json += "\"sensor\":\"HC-SR04\",";
  json += "\"timestamp\":" + isoNow() + ",";
  json += "\"last_measurement_ms\":" + String(last_valid_ms) + ",";
  json += "\"uptime_s\":" + String(millis() / 1000) + ",";
  json += "\"samples\":" + String(total_samples) + ",";
  json += "\"invalid\":" + String(invalid_samples) + ",";
  json += "\"ip\":\"" + (WiFi.status() == WL_CONNECTED ? WiFi.localIP().toString() : String("0.0.0.0")) + "\"";
  json += "}";
  return json;
}

// ---------------------------------------------------------------- HTTP
static void handleDistance() {
  server.sendHeader("Access-Control-Allow-Origin", "*");
  server.sendHeader("Cache-Control", "no-store");
  server.send(200, "application/json", buildDistanceJson());
}

static void handleHealth() {
  String json = "{";
  json += "\"device\":\"AURORA_SONAR\",";
  json += "\"status\":\"" + sensor_status + "\",";
  json += "\"sensor\":\"HC-SR04\",";
  json += "\"trig_pin\":" + String(TRIG_PIN) + ",";
  json += "\"echo_pin\":" + String(ECHO_PIN) + ",";
  json += "\"echo_divider\":\"1k/2k to 3.3V\",";
  json += "\"ip\":\"" + (WiFi.status() == WL_CONNECTED ? WiFi.localIP().toString() : String("0.0.0.0")) + "\",";
  json += "\"hostname\":\"" HOSTNAME ".local\",";
  json += "\"rssi\":" + String(WiFi.status() == WL_CONNECTED ? WiFi.RSSI() : 0) + ",";
  json += "\"uptime_s\":" + String(millis() / 1000) + ",";
  json += "\"samples\":" + String(total_samples) + ",";
  json += "\"invalid\":" + String(invalid_samples) + ",";
  json += "\"consecutive_invalid\":" + String(consecutive_invalid) + ",";
  json += "\"distance_cm\":" + (sensorUsable() && !isnan(medianCm()) ? String(medianCm(), 1) : String("null")) + ",";
  json += "\"last_ok_ms\":" + String(last_valid_ms) + ",";
  json += "\"free_heap\":" + String(ESP.getFreeHeap());
  json += "}";
  server.sendHeader("Access-Control-Allow-Origin", "*");
  server.sendHeader("Cache-Control", "no-store");
  server.send(200, "application/json", json);
}

static void handleRoot() {
  String html = "<!doctype html><meta charset=utf-8><title>AURORA-SONAR</title>";
  html += "<body style='background:#0d1118;color:#d7e0ee;font:14px system-ui;padding:20px'>";
  html += "<h1 style='letter-spacing:.2em'>AURORA-SONAR</h1>";
  html += "<p>ESP32 DevKit V1 + HC-SR04 - TRINETRA FOUNDATION</p>";
  html += "<p>IP <b>" + (WiFi.status() == WL_CONNECTED ? WiFi.localIP().toString() : String("0.0.0.0")) + "</b></p>";
  html += "<p><a style='color:#8fc1ff' href='/distance'>/distance</a> &nbsp; ";
  html += "<a style='color:#8fc1ff' href='/health'>/health</a></p></body>";
  server.send(200, "text/html", html);
}

static void handleNotFound() {
  server.send(404, "application/json", "{\"ok\":false,\"error\":\"unknown endpoint\"}");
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
  backoff *= 2;
  if (backoff > 30000) backoff = 30000;
}

static void onWiFiEvent(WiFiEvent_t event) {
  if (event == ARDUINO_EVENT_WIFI_STA_GOT_IP) {
    Serial.printf("[wifi] connected, IP: %s, RSSI: %d dBm\n",
                  WiFi.localIP().toString().c_str(), WiFi.RSSI());
    digitalWrite(STATUS_LED_PIN, HIGH);
    if (!mdns_started) {
      if (MDNS.begin(HOSTNAME)) {
        MDNS.addService("http", "tcp", HTTP_PORT);
        mdns_started = true;
        Serial.printf("[mdns] http://%s.local:%d/distance\n", HOSTNAME, HTTP_PORT);
      } else {
        Serial.println("[mdns] responder failed (use the IP address)");
      }
    }
    if (!time_configured) {
      configTime(0, 0, "pool.ntp.org", "time.nist.gov");   // best effort only
      time_configured = true;
    }
  } else if (event == ARDUINO_EVENT_WIFI_STA_DISCONNECTED) {
    Serial.println("[wifi] disconnected - reconnecting");
    digitalWrite(STATUS_LED_PIN, LOW);
  }
}

// ---------------------------------------------------------------- measurement
static void measureOnce() {
  total_samples++;
  float cm = readDistanceCm();
  if (isnan(cm)) {
    invalid_samples++;
    if (consecutive_invalid < 255) consecutive_invalid++;
    if (consecutive_invalid >= UNAVAILABLE_LIMIT) {
      sensor_status = "UNAVAILABLE";
    } else if (consecutive_invalid >= INVALID_LIMIT) {
      sensor_status = "INVALID";
    }
    return;
  }
  consecutive_invalid = 0;
  pushSample(cm);
  last_valid_cm = cm;
  last_valid_ms = millis();
  sensor_status = "ACTIVE";
}

// ---------------------------------------------------------------- setup/loop
void setup() {
  Serial.begin(115200);
  delay(300);
  Serial.println();
  Serial.println("=================================================");
  Serial.println(" TRINETRA FOUNDATION - AURORA ESP32 SONAR");
  Serial.println(" HC-SR04: TRIG=GPIO5  ECHO=GPIO18 (1k/2k divider)");
  Serial.println("=================================================");

  pinMode(TRIG_PIN, OUTPUT);
  pinMode(ECHO_PIN, INPUT);
  pinMode(STATUS_LED_PIN, OUTPUT);
  digitalWrite(TRIG_PIN, LOW);
  digitalWrite(STATUS_LED_PIN, LOW);

  for (uint8_t i = 0; i < MEDIAN_SAMPLES; i++) samples[i] = 0;

  WiFi.mode(WIFI_STA);
  WiFi.setHostname(HOSTNAME);
  WiFi.onEvent(onWiFiEvent);
#if USE_STATIC_IP
  WiFi.config(STATIC_IP, GATEWAY, SUBNET, DNS1);
  Serial.println("[wifi] static IP configured");
#endif
  connectWiFi();

  server.on("/", handleRoot);
  server.on("/distance", handleDistance);
  server.on("/health", handleHealth);
  server.onNotFound(handleNotFound);
  server.begin();
  Serial.printf("[http] listening on port %d\n", HTTP_PORT);

  // take a few samples before the first client asks
  for (uint8_t i = 0; i < MEDIAN_SAMPLES; i++) {
    measureOnce();
    delay(60);
  }
  last_sample_ms = millis();
  Serial.printf("[sonar] first reading: %s\n",
                isnan(last_valid_cm) ? "invalid" : String(last_valid_cm, 1).c_str());
}

void loop() {
  if (WiFi.status() != WL_CONNECTED) {
    connectWiFi();
    digitalWrite(STATUS_LED_PIN, (millis() / 400) % 2);
  }
  server.handleClient();

  uint32_t now = millis();
  if (now - last_sample_ms >= SAMPLE_INTERVAL_MS) {
    last_sample_ms = now;
    measureOnce();
    if (sensor_status == "ACTIVE") {
      digitalWrite(STATUS_LED_PIN, HIGH);
    } else if (sensor_status == "INVALID") {
      digitalWrite(STATUS_LED_PIN, (now / 250) % 2);   // fast blink
    } else {
      digitalWrite(STATUS_LED_PIN, LOW);               // sensor offline
    }
  }
}
