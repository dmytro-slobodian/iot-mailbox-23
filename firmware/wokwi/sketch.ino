// Поштова скринька (варіант 23) — прошивка ESP32 для Wokwi.
//
//   геркон (слайдер у Wokwi) -> GPIO4 (INPUT_PULLUP) -> дебаунс -> подія -> MQTT/TLS (QoS 1) -> брокер
//   команда led_on / led_off  <- брокер <- обробник;  ACK публікується ПІСЛЯ застосування команди
//
// Контакт геркона: дверцята ЗАЧИНЕНО (магніт поруч) -> контакт замкнений -> пін = LOW -> value 0
//                  дверцята ВІДЧИНЕНО               -> контакт розімкнений -> пін = HIGH -> value 1
//
// Файли проєкту: sketch.ino, mailbox_core.h, certs.h, secrets.h (з secrets.example.h), diagram.json, libraries.txt

#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <MQTT.h>          // бібліотека "MQTT" (arduino-mqtt, 256dpi): QoS 1, last will
#include <esp_system.h>
#if __has_include(<esp_random.h>)
#include <esp_random.h>    // esp_fill_random: в Arduino core 3.x (ESP-IDF 5) оголошено тут
#endif
#include <sys/time.h>

#include "certs.h"
#include "mailbox_core.h"
#include "secrets.h"       // WIFI_SSID, WIFI_PASS, WIFI_CHANNEL, MQTT_HOST, MQTT_PORT, MQTT_USER, MQTT_PASS

// ----------------------------------------------------------------------------------------- налаштування
static const char DEVICE_ID[] = "mailbox-23";
static const char TOPIC_PREFIX[] = "pzir/course";
static const char FW_VERSION[] = "1.0.0";

constexpr uint8_t PIN_REED = 4;            // геркон між GPIO4 і GND, внутрішня підтяжка до 3V3
constexpr uint8_t PIN_LED = 2;             // виконавець: LED через резистор 330 Ом
constexpr uint32_t DEBOUNCE_MS = 50;
constexpr uint32_t HEARTBEAT_MS = 30000;   // періодичне підтвердження поточного стану
constexpr uint32_t WIFI_RETRY_MS = 10000;
constexpr uint32_t MQTT_BACKOFF_MIN_MS = 2000;
constexpr uint32_t MQTT_BACKOFF_MAX_MS = 30000;
constexpr int64_t TIME_VALID_AFTER_MS = 1700000000000LL;   // після 2023-11-14 — вважаємо, що NTP синхронізовано

// ----------------------------------------------------------------------------------------------- стан
static char T_TELEMETRY[64], T_COMMAND[64], T_ACK[64], T_STATUS[64];

static WiFiClientSecure net;
static MQTTClient mqtt(768);

static mbx::Debouncer deb(DEBOUNCE_MS);
static mbx::CommandCache cache;
static mbx::EventQueue evq;

static uint32_t seq = 0;
static bool baselineDone = false;
static uint32_t lastBeat = 0;
static uint32_t lastWifiTry = 0;
static uint32_t nextMqttTry = 0;
static uint32_t mqttBackoff = MQTT_BACKOFF_MIN_MS;

// Команда з callback передається в loop() через один буфер (publish QoS>0 усередині callback заборонено).
static char pendingCmd[256];
static volatile bool cmdPending = false;

// Черга ACK (на випадок, якщо зв'язок зник між виконанням команди й відповіддю).
struct PendingAck { char id[mbx::CommandCache::ID_MAX + 1]; mbx::Status st; bool used; };
static PendingAck acks[4];

// ------------------------------------------------------------------------------------------- допоміжне
static int64_t nowMs() {
  struct timeval tv;
  gettimeofday(&tv, nullptr);
  return (int64_t)tv.tv_sec * 1000LL + tv.tv_usec / 1000;
}
static bool timeSynced() { return nowMs() > TIME_VALID_AFTER_MS; }

static bool readClosed() { return digitalRead(PIN_REED) == LOW; }   // LOW = контакт замкнений = зачинено

static void newUuid(char out[37]) {
  uint8_t r[16];
  esp_fill_random(r, sizeof(r));
  mbx::format_uuid_v4(r, out);
}

static void enqueueState(bool closed, const char* why) {
  mbx::PendingEvent e;
  newUuid(e.id);                         // id і час фіксуємо в момент виявлення
  e.t_ms = nowMs();
  e.value = closed ? 0 : 1;
  e.seq = ++seq;
  if (evq.push(e)) Serial.println("[queue] переповнення: відкинуто найстаршу подію");
  char ts[32];
  mbx::format_iso_utc_ms(e.t_ms, ts, sizeof ts);
  Serial.printf("[evt] %s seq=%lu value=%d (%s) id=%s t=%s\n", why, (unsigned long)e.seq, e.value,
                e.value ? "open" : "closed", e.id, ts);
}

// ----------------------------------------------------------------------------------------------- MQTT
static void onMessage(String &topic, String &payload) {
  if (topic != T_COMMAND) return;
  if (cmdPending || payload.length() >= sizeof(pendingCmd)) {
    Serial.println("[cmd] відкинуто (буфер зайнятий або повідомлення завелике)");
    return;
  }
  strncpy(pendingCmd, payload.c_str(), sizeof(pendingCmd) - 1);
  pendingCmd[sizeof(pendingCmd) - 1] = '\0';
  cmdPending = true;
}

static bool connectMqtt() {
  if (!mqtt.connect(DEVICE_ID, MQTT_USER, MQTT_PASS)) {
    Serial.printf("[mqtt] помилка підключення, lastError=%d\n", (int)mqtt.lastError());
    return false;
  }
  mqtt.subscribe(T_COMMAND, 1);
  mqtt.publish(T_STATUS, "online", true, 1);
  Serial.println("[mqtt] підключено, підписано на command, status=online");
  return true;
}

static void flushEvents() {
  for (int i = 0; i < 4 && mqtt.connected(); i++) {          // не більше 4 за прохід, щоб loop лишався чутливим
    mbx::PendingEvent e;
    if (!evq.peek(&e)) return;
    char ts[32], body[384];
    mbx::format_iso_utc_ms(e.t_ms, ts, sizeof ts);
    int n = mbx::build_telemetry(body, sizeof body, e.id, DEVICE_ID, ts, e.value, e.seq);
    if (n <= 0 || n >= (int)sizeof body) { evq.pop(); continue; }   // не повинно траплятися
    if (!mqtt.publish(T_TELEMETRY, body, false, 1)) {
      Serial.println("[mqtt] publish не вдався, подію збережено в черзі");
      return;
    }
    evq.pop();
  }
}

static void queueAck(const char* id, mbx::Status st) {
  for (auto &a : acks) {
    if (!a.used) {
      strncpy(a.id, id, sizeof(a.id) - 1);
      a.id[sizeof(a.id) - 1] = '\0';
      a.st = st;
      a.used = true;
      return;
    }
  }
  Serial.println("[ack] черга ACK заповнена, відповідь втрачено (сервер покаже unknown)");
}

static void flushAcks() {
  for (auto &a : acks) {
    if (!a.used || !mqtt.connected()) continue;
    char ts[32], body[192];
    mbx::format_iso_utc_ms(nowMs(), ts, sizeof ts);
    mbx::build_ack(body, sizeof body, DEVICE_ID, a.id, a.st, ts);
    if (mqtt.publish(T_ACK, body, false, 1)) {
      Serial.printf("[ack] %s -> %s\n", a.id, mbx::status_str(a.st));
      a.used = false;
    }
  }
}

static void processCommand() {
  mbx::Command c;
  mbx::ParseResult pr = mbx::parse_command(pendingCmd, &c);
  if (pr == mbx::ParseResult::BadJson || pr == mbx::ParseResult::BadId) {
    Serial.println("[cmd] некоректна команда без id — ACK неможливий, ігноруємо");
    cmdPending = false;
    return;
  }
  bool apply = false;
  mbx::Status st = mbx::evaluate(cache, c, nowMs(), &apply);
  if (apply) digitalWrite(PIN_LED, c.action == mbx::CmdAction::LedOn ? HIGH : LOW);   // спочатку застосувати...
  Serial.printf("[cmd] id=%s result=%s apply=%d led=%d\n", c.id, mbx::status_str(st), apply, digitalRead(PIN_LED));
  queueAck(c.id, st);                                                                  // ...потім підтвердити
  cmdPending = false;
}

// -------------------------------------------------------------------------------------- підключення
static void maintainConnectivity() {
  if (WiFi.status() != WL_CONNECTED) {
    if (millis() - lastWifiTry >= WIFI_RETRY_MS) {
      lastWifiTry = millis();
      Serial.println("[wifi] підключення…");
      WiFi.begin(WIFI_SSID, WIFI_PASS, WIFI_CHANNEL);
    }
    return;
  }
  if (!timeSynced()) {
    static uint32_t lastNtp = 0;
    if (lastNtp == 0 || millis() - lastNtp > 5000) {
      lastNtp = millis();
      configTime(0, 0, "pool.ntp.org", "time.google.com");
      Serial.println("[ntp] очікуємо синхронізацію часу…");
    }
    return;
  }
  if (!baselineDone) {                                  // перша подія після старту — поточний стан
    deb.reset(readClosed(), millis());
    enqueueState(deb.state(), "baseline");
    baselineDone = true;
    lastBeat = millis();
  }
  if (!mqtt.connected() && (int32_t)(millis() - nextMqttTry) >= 0) {
    if (connectMqtt()) {
      mqttBackoff = MQTT_BACKOFF_MIN_MS;
    } else {
      nextMqttTry = millis() + mqttBackoff;
      mqttBackoff = (mqttBackoff * 2 > MQTT_BACKOFF_MAX_MS) ? MQTT_BACKOFF_MAX_MS : mqttBackoff * 2;   // експоненційна затримка
    }
  }
}

// ------------------------------------------------------------------------------------------ Arduino
void setup() {
  Serial.begin(115200);
  pinMode(PIN_REED, INPUT_PULLUP);
  pinMode(PIN_LED, OUTPUT);
  digitalWrite(PIN_LED, LOW);                          // безпечний початковий стан виконавця

  snprintf(T_TELEMETRY, sizeof T_TELEMETRY, "%s/%s/telemetry", TOPIC_PREFIX, DEVICE_ID);
  snprintf(T_COMMAND, sizeof T_COMMAND, "%s/%s/command", TOPIC_PREFIX, DEVICE_ID);
  snprintf(T_ACK, sizeof T_ACK, "%s/%s/ack", TOPIC_PREFIX, DEVICE_ID);
  snprintf(T_STATUS, sizeof T_STATUS, "%s/%s/status", TOPIC_PREFIX, DEVICE_ID);

  Serial.printf("\n=== mailbox-23 fw %s ===\n", FW_VERSION);

  net.setCACert(ROOT_CA_PEM);                          // перевіряємо сертифікат брокера (без setInsecure)
  mqtt.begin(MQTT_HOST, MQTT_PORT, net);
  mqtt.setKeepAlive(30);
  mqtt.setCleanSession(false);                         // команди QoS 1 дочікуються, поки пристрій офлайн
  mqtt.setWill(T_STATUS, "offline", true, 1);
  mqtt.onMessage(onMessage);

  WiFi.mode(WIFI_STA);
  lastWifiTry = millis();
  WiFi.begin(WIFI_SSID, WIFI_PASS, WIFI_CHANNEL);
  Serial.println("[wifi] підключення…");
}

void loop() {
  mqtt.loop();
  maintainConnectivity();

  if (baselineDone) {
    if (deb.update(readClosed(), millis())) enqueueState(deb.state(), "change");
    if (mqtt.connected() && millis() - lastBeat >= HEARTBEAT_MS) {
      lastBeat = millis();
      enqueueState(deb.state(), "heartbeat");
    }
  }

  if (cmdPending) processCommand();
  flushEvents();
  flushAcks();
  delay(2);
}
