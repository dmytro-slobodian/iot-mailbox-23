// Хост-симуляція РЕАЛЬНОГО коду sketch.ino: керований час (millis і UTC), програмний пін геркона,
// заглушки WiFi/MQTT. Протокол зі сторінки Python (tests/sim_firmware_e2e.py) — через stdin/stdout:
//   stdout:  PUB\t<sim_ms>\t<topic>\t<qos>\t<retained>\t<payload>   — що пристрій опублікував
//            LED\t<sim_ms>\t<0|1>                                    — зміна виходу LED
//            SYNC\t<sim_ms>                                          — пауза: чекаємо відповідь
//   stdin:   NOCMD | CMD\t<json>                                     — відповідь на SYNC
// Це НЕ емулятор ESP32 і не доказ роботи на Wokwi: перевіряється лише логіка скетча та сумісність форматів.
//
// Збірка: g++ -std=gnu++11 -O0 -Istubs -I../wokwi sim_sketch.cpp -o sim_sketch

#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/time.h>

#include <string>
#include <vector>

#ifdef _MSC_VER                 // MSVC (Windows без g++): sys/time.h береться зі stubs_msvc/
#define __attribute__(x)
#endif

// ------------------------------------------------------------------------------ заглушки Arduino
#define PROGMEM
#define HIGH 1
#define LOW 0
#define INPUT_PULLUP 2
#define OUTPUT 1
#define WL_CONNECTED 3
#define WIFI_STA 1
typedef unsigned char byte;

static uint64_t g_base_ms = 0;     // UTC на початку симуляції
static uint32_t g_millis = 0;
static int g_pin_reed = LOW;       // LOW = контакт замкнений = зачинено
static int g_led = 0;

static unsigned long millis() { return g_millis; }
static void delay(unsigned long ms) { g_millis += (uint32_t)ms; }
static void pinMode(uint8_t, uint8_t) {}
static int digitalRead(uint8_t pin) { return pin == 4 ? g_pin_reed : g_led; }
static void digitalWrite(uint8_t pin, uint8_t v) {
  if (pin == 2 && g_led != v) { g_led = v; printf("LED\t%u\t%d\n", g_millis, v); fflush(stdout); }
  else if (pin == 2) { g_led = v; }
}
static int sim_gettimeofday(struct timeval* tv, void*) {
  uint64_t ms = g_base_ms + g_millis;
  tv->tv_sec = (time_t)(ms / 1000);
  tv->tv_usec = (suseconds_t)((ms % 1000) * 1000);
  return 0;
}
#define gettimeofday sim_gettimeofday

struct String {
  std::string s;
  String(const char* c = "") : s(c) {}
  const char* c_str() const { return s.c_str(); }
  size_t length() const { return s.size(); }
  bool operator!=(const char* o) const { return s != o; }
  bool operator==(const char* o) const { return s == o; }
};
struct SerialT {
  void begin(unsigned long) {}
  void println(const char* t) { fprintf(stderr, "%s\n", t); }
  void printf(const char* f, ...) __attribute__((format(printf, 2, 3))) {
    va_list a; va_start(a, f); vfprintf(stderr, f, a); va_end(a);
  }
};
static SerialT Serial;
static void configTime(long, int, const char*, const char* = nullptr) {}

struct WiFiClass {
  int status() { return WL_CONNECTED; }
  void begin(const char*, const char* = nullptr, int32_t = 0) {}
  void mode(int) {}
};
static WiFiClass WiFi;
struct Client { virtual ~Client() {} };
struct WiFiClient : Client {};
struct WiFiClientSecure : WiFiClient { void setCACert(const char*) {} };
static void esp_fill_random(void* buf, size_t len) {
  static uint32_t x = 0x12345678u;                 // детермінований псевдовипадковий потік
  uint8_t* p = (uint8_t*)buf;
  for (size_t i = 0; i < len; i++) { x = x * 1664525u + 1013904223u; p[i] = (uint8_t)(x >> 24); }
}

typedef int lwmqtt_err_t;
typedef void (*MQTTClientCallbackSimple)(String& topic, String& payload);
static bool g_inject_pending = false;
static std::string g_inject_payload;
struct MQTTClient {
  bool conn = false;
  MQTTClientCallbackSimple cb = nullptr;
  MQTTClient(int = 128) {}
  void begin(const char[], int, Client&) {}
  void onMessage(MQTTClientCallbackSimple f) { cb = f; }
  void setWill(const char[], const char[], bool, int) {}
  void setKeepAlive(int) {}
  void setCleanSession(bool) {}
  bool connect(const char[], const char[], const char[], bool = false) { conn = true; return true; }
  bool publish(const char topic[], const char payload[], bool retained, int qos) {
    printf("PUB\t%u\t%s\t%d\t%d\t%s\n", g_millis, topic, qos, (int)retained, payload);
    fflush(stdout);
    return true;
  }
  bool subscribe(const char[], int) { return true; }
  bool loop() {
    if (g_inject_pending && cb) {
      g_inject_pending = false;
      String t("pzir/course/mailbox-23/command"), p(g_inject_payload.c_str());
      cb(t, p);
    }
    return conn;
  }
  bool connected() { return conn; }
  lwmqtt_err_t lastError() { return 0; }
};

// ------------------------------------------------------------------------------ код пристрою без змін
#include "../wokwi/sketch.ino"

// ------------------------------------------------------------------------------ сценарій
struct Act { uint32_t at; int kind; int v; };   // kind: 0 = пін, 1 = SYNC
static const Act SCENARIO[] = {
    // відчиняємо з брязкотом (5 перемикань за 12 мс), тримаємо ~3 с
    {12000, 0, HIGH}, {12003, 0, LOW}, {12006, 0, HIGH}, {12009, 0, LOW}, {12012, 0, HIGH},
    // зачиняємо з брязкотом
    {15000, 0, LOW}, {15004, 0, HIGH}, {15008, 0, LOW},
    // коротке відчинення 400 мс (< 1000 мс) — не повинно давати mail_event
    {20000, 0, HIGH}, {20400, 0, LOW},
    {17000, 1, 0},   // SYNC 1: сервер віддає команду led_on
    {19000, 1, 0},   // SYNC 2: та сама команда вдруге (дубль)
    {21000, 1, 0},   // SYNC 3: прострочена команда
};

// Необов'язковий сценарій із файлу (3-й аргумент): рядки "<мс> <kind> <v>", kind 0 = пін, 1 = SYNC.
static std::vector<Act> g_scen(SCENARIO, SCENARIO + sizeof(SCENARIO) / sizeof(SCENARIO[0]));
static void load_scenario(const char* path) {
  FILE* f = fopen(path, "r");
  if (!f) { fprintf(stderr, "cannot open scenario %s\n", path); exit(3); }
  g_scen.clear();
  unsigned long at; int kind, v;
  while (fscanf(f, "%lu %d %d", &at, &kind, &v) == 3) g_scen.push_back(Act{(uint32_t)at, kind, v});
  fclose(f);
}

int main(int argc, char** argv) {
  g_base_ms = argc > 1 ? strtoull(argv[1], nullptr, 10) : 1795982400000ULL;
  const uint32_t END_MS = argc > 2 ? (uint32_t)strtoul(argv[2], nullptr, 10) : 65000;
  if (argc > 3) load_scenario(argv[3]);
  setup();

  // впорядкуємо сценарій за часом
  const int N = (int)g_scen.size();
  std::vector<char> done(N, 0);

  while (g_millis <= END_MS) {
    for (;;) {                                         // виконуємо всі дії, час яких настав, у порядку часу
      int best = -1;
      for (int i = 0; i < N; i++)
        if (!done[i] && g_scen[i].at <= g_millis && (best < 0 || g_scen[i].at < g_scen[best].at)) best = i;
      if (best < 0) break;
      done[best] = 1;
      if (g_scen[best].kind == 0) {
        g_pin_reed = g_scen[best].v;
      } else {
        printf("SYNC\t%u\n", g_millis);
        fflush(stdout);
        char line[1024];
        if (!fgets(line, sizeof line, stdin)) return 2;
        if (strncmp(line, "CMD\t", 4) == 0) {
          g_inject_payload = line + 4;
          while (!g_inject_payload.empty() && (g_inject_payload.back() == '\n' || g_inject_payload.back() == '\r'))
            g_inject_payload.pop_back();
          g_inject_pending = true;
        }
      }
    }
    loop();
  }
  printf("END\t%u\n", g_millis);
  return 0;
}
