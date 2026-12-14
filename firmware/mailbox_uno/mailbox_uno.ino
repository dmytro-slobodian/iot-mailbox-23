// Поштова скринька (варіант 23): Arduino Uno + ESP-01 (ESP8266, AT-команди) + 2 x MC-38.
//
//   D2  геркон "slot" — щілина для листів (цикл відчинили-зачинили = пошта надійшла)
//   D3  геркон "door" — дверцята видачі   (цикл = пошту забрали)
//   D13 світлодіод "є пошта" (виконавець команд led_on / led_off)
//   D0/D1 апаратний UART 115200 бод — ESP-01
//
// Геркон між виводом і GND, увімкнена внутрішня підтяжка:
//   зачинено (магніт поруч) -> контакт замкнений -> LOW  -> value 0
//   відчинено               -> контакт розімкнений -> HIGH -> value 1
//
// MQTT 3.1.1 поверх TCP (ESP-01 у SimulIDE не підтримує TLS). Одне повідомлення QoS 1 в дорозі.

#include <Arduino.h>

#include "mailbox_core.h"
#if __has_include("secrets.h")
#include "secrets.h"
#else
#include "secrets.example.h"
#endif

static const uint8_t PIN_SENSOR[2] = {2, 3};   // slot, door
static const uint8_t PIN_LED = 13;

static const uint32_t HEARTBEAT_MS = 30000;    // поточний стан давачів, щоб сервер не вважав його застарілим
static const uint32_t TIME_RETRY_MS = 3000;
static const uint32_t TIME_RESYNC_MS = 60000;
static const uint32_t ACK_WAIT_MS = 5000;      // чекаємо PUBACK, потім повторюємо з DUP
static const uint32_t PING_MS = 15000;
static const uint32_t SILENCE_MS = 45000;      // нічого від брокера — з'єднання вважаємо втраченим

static const char CLIENT_ID[] = "mailbox-23";
static const char T_TELEMETRY[] PROGMEM = "pzir/course/mailbox-23/telemetry";
static const char T_COMMAND[] PROGMEM = "pzir/course/mailbox-23/command";
static const char T_ACK[] PROGMEM = "pzir/course/mailbox-23/ack";
static const char T_STATUS[] PROGMEM = "pzir/course/mailbox-23/status";
static const char T_TIME_REQ[] PROGMEM = "pzir/course/mailbox-23/time_req";
static const char T_TIME[] PROGMEM = "pzir/course/mailbox-23/time";

static mbx::LinkParser parser;
static mbx::Clock clk;
static mbx::EventQueue events;
static mbx::CommandBook book;
static mbx::Debouncer deb[2];

// Єдине повідомлення QoS 1 в дорозі: пакет лежить у tx, доки не прийде PUBACK.
enum Kind : uint8_t { K_NONE, K_ONLINE, K_ACK, K_EVENT };
static uint8_t tx[340];
static Kind flightKind = K_NONE;
static uint16_t flightStart, flightLen, flightId, nextId = 1;
static uint32_t flightAt;
static uint8_t flightTries;
static bool flightAcked;

static bool session = false;
static bool linkOpen = false;                             // чи є відкрите TCP-з'єднання
static bool needOnline = false;
static bool gotConnack = false, gotSuback = false, gotTime = false;
static uint8_t connackCode;
static uint16_t pubackQueue[4];
static uint8_t pubackCount = 0;
static uint32_t timeSentAt = 0, lastTimeAsk = 0, lastBeat = 0, lastPing = 0, lastRx = 0, lastByte = 0;
static uint32_t nextConnect = 0, backoff = 2000;

// ------------------------------------------------------------------------------ давачі й прийом
static bool readOpen(uint8_t i) { return digitalRead(PIN_SENSOR[i]) == HIGH; }

static void sampleSensors() {
  for (uint8_t i = 0; i < 2; i++)
    if (deb[i].update(readOpen(i), millis())) events.push(i, deb[i].state() ? 1 : 0, millis());
}

static bool topicIs(const uint8_t* topic, uint16_t len, const char* expected_P) {
  return len == strlen_P(expected_P) && memcmp_P(topic, expected_P, len) == 0;
}

// Лише запам'ятовує прийняте: відправляти звідси не можна (пакет міг прийти посеред відправки).
static void onPacket() {
  const uint8_t kind = parser.type() & 0xF0;
  const uint8_t* b = parser.body();
  const uint16_t len = parser.length();
  lastRx = millis();

  if (kind == 0x20) {
    gotConnack = true;
    connackCode = b[1];
  } else if (kind == 0x90) {
    gotSuback = true;
  } else if (kind == 0x40) {
    if (flightKind != K_NONE && (uint16_t)((b[0] << 8) | b[1]) == flightId) flightAcked = true;
  } else if (kind == 0x30) {
    const uint8_t qos = (parser.type() >> 1) & 3;
    if (len < 2) return;
    const uint16_t tlen = (uint16_t)((b[0] << 8) | b[1]);
    uint16_t at = (uint16_t)(2 + tlen);
    uint16_t id = 0;
    if (qos) {
      if (at + 2 > len) return;
      id = (uint16_t)((b[at] << 8) | b[at + 1]);
      at += 2;
    }
    if (at > len) return;
    const bool isCommand = topicIs(b + 2, tlen, T_COMMAND);
    const bool isTime = topicIs(b + 2, tlen, T_TIME);
    char* payload = (char*)b + at;                       // буфер парсера має запас на '\0'
    ((uint8_t*)b)[len] = '\0';
    bool accept = true;
    if (isCommand) {
      mbx::Command c;
      if (mbx::parse_command(payload, &c)) accept = book.add(c) != mbx::CommandBook::FULL;
    } else if (isTime) {
      uint32_t t0;
      char utc[32];
      mbx::Stamp s;
      if (mbx::json_u32(payload, "t0", &t0) && t0 == timeSentAt && mbx::json_str(payload, "utc", utc, sizeof utc) &&
          mbx::parse_iso(utc, &s)) {
        clk.sync(s, t0, millis());
        gotTime = true;
      }
    }
    // Черга команд повна -> PUBACK не надсилаємо, брокер доставить команду повторно.
    if (qos && accept && pubackCount < 4) pubackQueue[pubackCount++] = id;
  }
}

static void pump() {
  while (Serial.available()) {
    lastByte = millis();
    if (parser.feed((uint8_t)Serial.read())) onPacket();
  }
}

static void idle() {
  pump();
  sampleSensors();
  if (parser.in_packet() && millis() - lastByte > 200) parser.reset();    // обірваний пакет
}

// ------------------------------------------------------------------------------ виконавець
static void executeCommands() {
  if (!clk.synced()) return;                              // без часу не можна перевірити expires_at
  mbx::Record* r;
  while ((r = book.next_to_execute()) != nullptr) {
    const uint32_t now = millis();
    r->status = mbx::CommandBook::decide(*r, clk.at(now));
    if (r->status == mbx::ST_APPLIED) digitalWrite(PIN_LED, r->action == mbx::ACT_ON ? HIGH : LOW);
    r->led = digitalRead(PIN_LED) == HIGH ? 1 : 0;        // фактичний стан виводу, а не намір
    r->exec_ms = millis();                                // момент виконання, а не відправлення ACK
    r->ack_pending = true;
  }
}

// ------------------------------------------------------------------------------ ESP-01
static bool waitFlag(uint8_t wanted, uint32_t timeoutMs) {
  const uint32_t start = millis();
  while (millis() - start < timeoutMs) {
    idle();
    if (parser.flags & wanted) return true;
    if (parser.flags & mbx::LinkParser::F_ERROR) return false;
  }
  return false;
}

static void send_P(const __FlashStringHelper* text) {
  PGM_P p = reinterpret_cast<PGM_P>(text);
  for (char c; (c = pgm_read_byte(p)) != 0; ++p) {
    Serial.write(c);
    pump();
  }
}

static bool at(const __FlashStringHelper* command, uint8_t wanted = mbx::LinkParser::F_OK, uint32_t timeoutMs = 3000) {
  parser.flags = 0;
  send_P(command);
  send_P(F("\r\n"));
  return waitFlag(wanted, timeoutMs);
}

// Модуль ESP-01 у SimulIDE має один буфер відповіді без черги: байти з мережі можуть затерти
// запрошення '>' або "SEND OK". Тому без '>' (і без ERROR) дані все одно передаються — модуль уже
// чекає саме на них, а відсутність "SEND OK" не є помилкою: доставку підтверджує PUBACK.
static bool sendBytes(const uint8_t* data, uint16_t len) {
  while (parser.in_packet()) idle();       // спочатку дочитуємо пакет, що саме приймається
  parser.flags = 0;
  Serial.print(F("AT+CIPSEND="));
  Serial.print(len);
  send_P(F("\r\n"));
  waitFlag(mbx::LinkParser::F_PROMPT, 500);
  if (parser.flags & mbx::LinkParser::F_ERROR) return false;
  for (uint16_t i = 0; i < len; i++) {
    Serial.write(data[i]);
    pump();
  }
  send_P(F("\r\n"));
  waitFlag(mbx::LinkParser::F_SENT, 500);
  return !(parser.flags & mbx::LinkParser::F_ERROR);
}

static void dropSession() {
  session = false;
  nextConnect = millis() + backoff;
  backoff = backoff >= 15000 ? 30000 : backoff * 2;
}

static bool waitPacket(const bool& got, uint32_t timeoutMs) {
  const uint32_t start = millis();
  while (!got && millis() - start < timeoutMs) idle();
  return got;
}

static void waitQuiet(uint32_t ms) {
  lastByte = millis();
  while (millis() - lastByte < ms) idle();
}

static bool connectSession() {
  parser.reset();
  pubackCount = 0;                                        // підтвердження попереднього з'єднання не чинні
  if (!at(F("AT"))) return false;
  at(F("ATE0"));                                          // вимикаємо ехо (помилка не критична)
  if (!at(F("AT+CWMODE=1"))) return false;
  if (!at(F("AT+CWJAP=\"" WIFI_SSID "\",\"" WIFI_PASS "\""), mbx::LinkParser::F_OK, 15000)) return false;
  if (!at(F("AT+CIPMUX=0"))) return false;
  // CIPCLOSE лише коли є що закривати: без з'єднання модуль SimulIDE аварійно завершує симулятор.
  // Якщо з'єднання лишилось після перезапуску Uno, брокер сам розірве його на повторному CONNECT.
  if (linkOpen) {
    at(F("AT+CIPCLOSE"), mbx::LinkParser::F_OK, 1000);
    linkOpen = false;
  }

  parser.flags = 0;
  Serial.print(F("AT+CIPSTART=\"TCP\",\"" BROKER_HOST "\","));
  Serial.print(BROKER_PORT);
  send_P(F("\r\n"));
  if (!waitFlag(mbx::LinkParser::F_CONNECT, 10000)) return false;
  linkOpen = true;

  uint8_t packet[160];
  uint16_t len = mbx::build_connect(packet, CLIENT_ID, T_STATUS, BROKER_USER, BROKER_PASS, 30);
  gotConnack = false;
  if (!sendBytes(packet, len) || !waitPacket(gotConnack, 5000) || connackCode != 0) return false;
  waitQuiet(500);      // брокер одразу віддає накопичені команди: приймаємо їх до наступної відправки

  len = mbx::build_subscribe(packet, nextId++, T_COMMAND, T_TIME);
  gotSuback = false;
  if (!sendBytes(packet, len) || !waitPacket(gotSuback, 5000)) return false;
  return true;
}

// ------------------------------------------------------------------------------ відправлення
static void askTime() {
  uint8_t packet[64];
  const uint16_t off = mbx::publish_offset(T_TIME_REQ, 0);
  timeSentAt = millis();
  const int n = snprintf_P((char*)packet + off, sizeof(packet) - off, PSTR("{\"t0\":%lu}"), (unsigned long)timeSentAt);
  uint16_t len;
  const uint16_t start = mbx::finish_publish(packet, T_TIME_REQ, (uint16_t)n, 0, false, 0, &len);
  lastTimeAsk = millis();
  gotTime = false;
  if (!sendBytes(packet + start, len)) dropSession();
  else waitPacket(gotTime, 1500);          // поки чекаємо відповідь, нічого іншого не відправляємо
}

// Готує наступне повідомлення QoS 1: статус, далі ACK, далі телеметрія.
static bool prepareNext() {
  const char* topic;
  uint16_t off;
  int n;
  bool retain = false;
  mbx::Record* r = clk.synced() ? book.next_ack() : nullptr;
  if (needOnline) {
    topic = T_STATUS;
    off = mbx::publish_offset(topic, 1);
    memcpy_P(tx + off, PSTR("online"), 6);
    n = 6;
    retain = true;
    needOnline = false;
    flightKind = K_ONLINE;
  } else if (r) {
    topic = T_ACK;
    off = mbx::publish_offset(topic, 1);
    n = mbx::build_ack((char*)tx + off, sizeof(tx) - off, *r, clk.boot(), clk.at(r->exec_ms));
    r->ack_pending = false;
    flightKind = K_ACK;
  } else {
    mbx::SensorEvent e;
    if (!clk.synced() || !events.pop(&e)) return false;
    topic = T_TELEMETRY;
    off = mbx::publish_offset(topic, 1);
    n = mbx::build_telemetry((char*)tx + off, sizeof(tx) - off, e, clk.boot(), clk.at_monotonic(e.uptime_ms));
    flightKind = K_EVENT;
  }
  flightId = nextId++;
  if (!nextId) nextId = 1;
  flightStart = mbx::finish_publish(tx, topic, (uint16_t)n, 1, retain, flightId, &flightLen);
  flightTries = 0;
  flightAcked = false;
  return true;
}

static void sendFlight() {
  if (flightTries) tx[flightStart] |= 0x08;               // прапорець DUP
  ++flightTries;
  flightAt = millis();
  if (!sendBytes(tx + flightStart, flightLen)) dropSession();
}

static void serviceSession() {
  if (parser.flags & mbx::LinkParser::F_CLOSED) {
    parser.flags = 0;
    linkOpen = false;
    dropSession();
    return;
  }
  if (pubackCount) {
    uint8_t packet[4] = {0x40, 0x02, 0, 0};
    mbx::put_u16(packet + 2, pubackQueue[0]);
    --pubackCount;
    memmove(pubackQueue, pubackQueue + 1, pubackCount * sizeof(pubackQueue[0]));
    if (!sendBytes(packet, 4)) dropSession();
    return;
  }
  if (flightKind != K_NONE && flightAcked) flightKind = K_NONE;

  const uint32_t wait = clk.synced() ? TIME_RESYNC_MS : TIME_RETRY_MS;
  if (!lastTimeAsk || millis() - lastTimeAsk >= wait) {
    askTime();
    return;
  }
  if (flightKind == K_NONE) {
    if (prepareNext()) sendFlight();
  } else if (!flightTries) {                              // залишилось із попереднього з'єднання
    sendFlight();
  } else if (millis() - flightAt >= ACK_WAIT_MS) {
    if (flightTries >= 3) dropSession();
    else sendFlight();
  }
  if (session && millis() - lastPing >= PING_MS) {
    lastPing = millis();
    const uint8_t ping[2] = {0xC0, 0x00};
    if (!sendBytes(ping, 2)) dropSession();
  }
  if (session && millis() - lastRx >= SILENCE_MS) dropSession();
}

// ------------------------------------------------------------------------------ Arduino
void setup() {
  pinMode(PIN_LED, OUTPUT);
  digitalWrite(PIN_LED, LOW);                             // безпечний початковий стан виконавця
  for (uint8_t i = 0; i < 2; i++) pinMode(PIN_SENSOR[i], INPUT_PULLUP);
  Serial.begin(115200);
  delay(500);
  for (uint8_t i = 0; i < 2; i++) {                       // перші події — поточний стан обох давачів
    deb[i].reset(readOpen(i));
    events.push(i, deb[i].state() ? 1 : 0, millis());
  }
  lastBeat = millis();
}

void loop() {
  idle();
  executeCommands();
  // без зв'язку heartbeat не накопичуємо: інакше він витіснив би з черги справжні зміни стану
  if (session && !events.size() && millis() - lastBeat >= HEARTBEAT_MS) {
    lastBeat = millis();
    for (uint8_t i = 0; i < 2; i++) events.push(i, deb[i].state() ? 1 : 0, millis());
  }
  if (session) {
    serviceSession();
  } else if ((int32_t)(millis() - nextConnect) >= 0) {
    if (connectSession()) {
      session = true;
      needOnline = true;
      flightTries = 0;                                    // непідтверджене надішлемо ще раз
      lastTimeAsk = 0;
      lastRx = lastPing = millis();
      backoff = 2000;
    } else {
      dropSession();
    }
  }
}
