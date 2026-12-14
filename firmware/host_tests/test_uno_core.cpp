// Тести ядра прошивки Uno на ПК.
//   Windows (MSVC):  cl /std:c++17 /EHsc /utf-8 /I ..\mailbox_uno test_uno_core.cpp && test_uno_core.exe
//   Linux (g++):     g++ -std=c++17 -I ../mailbox_uno test_uno_core.cpp -o t && ./t
// Ключ --emit друкує JSON, який формує прошивка: ним перевіряється контракт серверною частиною.
#include <cstdio>
#include <string>
#include <vector>

#include "mailbox_core.h"

using namespace mbx;

static int checks = 0, failures = 0;
#define CHECK(cond)                                                \
  do {                                                             \
    ++checks;                                                      \
    if (!(cond)) {                                                 \
      ++failures;                                                  \
      std::printf("FAIL line %d: %s\n", __LINE__, #cond);          \
    }                                                              \
  } while (0)

static std::string iso(Stamp s) {
  char b[25];
  format_iso(s, b);
  return b;
}

static void test_debounce() {
  Debouncer d;
  d.reset(false);
  CHECK(!d.update(true, 1000));
  CHECK(!d.update(false, 1020));          // брязкіт: кандидата скасовано
  CHECK(!d.update(true, 1030));
  CHECK(!d.update(true, 1079));
  CHECK(d.update(true, 1080));            // 50 мс стабільно
  CHECK(d.state());
  CHECK(!d.update(true, 2000));
  CHECK(!d.update(false, 0xFFFFFFF0u));   // переповнення millis()
  CHECK(d.update(false, 0x00000030u));
}

static void test_time() {
  Stamp s;
  CHECK(parse_iso("2026-12-13T15:00:05.250Z", &s) && s.ms == 250);
  CHECK(iso(s) == "2026-12-13T15:00:05.250Z");
  CHECK(parse_iso("1970-01-01T00:00:00Z", &s) && s.sec == 0);
  CHECK(parse_iso("2000-02-29T23:59:59.9Z", &s) && iso(s) == "2000-02-29T23:59:59.900Z");
  CHECK(!parse_iso("2026-12-13 15:00:05Z", &s));
  CHECK(!parse_iso("2026-13-13T15:00:05Z", &s));
  CHECK(!parse_iso("2026-12-13T15:00:05+02:00", &s));
  CHECK(iso(add_ms({59, 900}, 200)) == "1970-01-01T00:01:00.100Z");
  CHECK(iso(add_ms({60, 100}, -200)) == "1970-01-01T00:00:59.900Z");
}

static void test_clock() {
  Clock c;
  CHECK(!c.synced());
  Stamp server;
  parse_iso("2026-12-13T15:00:00.000Z", &server);
  c.sync(server, 1000, 1200);             // запит тривав 200 мс -> +100
  CHECK(c.synced() && c.boot() == server.sec);
  CHECK(iso(c.at(1200)) == "2026-12-13T15:00:00.100Z");
  CHECK(iso(c.at(200)) == "2026-12-13T14:59:59.100Z");   // подія до синхронізації
  Stamp a = c.at_monotonic(5000);
  c.sync(add_ms(server, -3000), 6000, 6000);             // сервер «відстав»
  Stamp b = c.at_monotonic(5100);
  CHECK(!not_after(b, a));                               // час подій не йде назад
  CHECK(c.boot() == server.sec);                         // boot не змінюється після повторної синхронізації
}

static void test_events() {
  EventQueue q;
  for (int i = 0; i < 11; i++) q.push(0, i & 1, 100 * i);
  CHECK(q.size() == EventQueue::N && q.dropped() == 3);
  SensorEvent e;
  CHECK(q.pop(&e) && e.seq == 4);         // 1..3 втрачені: сервер побачить пропуск
  int n = 1;
  while (q.pop(&e)) n++;
  CHECK(n == 8 && e.seq == 11);
}

static Command cmd(const char* id, const char* action, const char* expires) {
  std::string j = std::string("{\"command_id\":\"") + id + "\",\"action\":\"" + action +
                  "\",\"issued_at\":\"2026-12-13T15:00:00.000Z\",\"expires_at\":\"" + expires + "\"}";
  Command c;
  CHECK(parse_command(j.c_str(), &c));
  return c;
}

static void test_commands() {
  Command c;
  CHECK(!parse_command("{\"action\":\"led_on\"}", &c));
  CHECK(!parse_command("{\"command_id\":\"a b\"}", &c));
  CHECK(cmd("c1", "blink", "2026-12-13T15:00:10.000Z").action == ACT_NONE);
  CHECK(cmd("c1", "led_on", "soon").action == ACT_NONE);

  Stamp now;
  parse_iso("2026-12-13T15:00:05.000Z", &now);
  CommandBook book;
  CHECK(book.add(cmd("a", "led_on", "2026-12-13T15:00:10.000Z")) == CommandBook::ADDED);
  CHECK(book.add(cmd("b", "led_off", "2026-12-13T15:00:04.000Z")) == CommandBook::ADDED);
  CHECK(book.add(cmd("a", "led_on", "2026-12-13T15:00:10.000Z")) == CommandBook::DUPLICATE);
  CHECK(book.next_ack() == nullptr);      // ще не виконано -> ACK немає

  Record* r = book.next_to_execute();     // порядок отримання
  CHECK(r && std::string(r->id) == "a" && CommandBook::decide(*r, now) == ST_APPLIED);
  r->status = ST_APPLIED;
  r->ack_pending = true;
  r = book.next_to_execute();
  CHECK(r && std::string(r->id) == "b" && CommandBook::decide(*r, now) == ST_EXPIRED);
  r->status = ST_EXPIRED;
  r->ack_pending = true;
  CHECK(book.next_to_execute() == nullptr);
  CHECK(std::string(book.next_ack()->id) == "a");
  book.next_ack()->ack_pending = false;
  book.next_ack()->ack_pending = false;
  CHECK(book.next_ack() == nullptr);
  CHECK(book.add(cmd("a", "led_on", "2026-12-13T15:00:10.000Z")) == CommandBook::DUPLICATE);
  CHECK(std::string(book.next_ack()->id) == "a");        // дубль -> повторний ACK без виконання
  CHECK(book.next_to_execute() == nullptr);

  CommandBook full;
  const char* ids[] = {"1", "2", "3", "4", "5", "6"};
  for (const char* id : ids) CHECK(full.add(cmd(id, "led_on", "2026-12-13T15:00:10.000Z")) == CommandBook::ADDED);
  CHECK(full.add(cmd("7", "led_on", "2026-12-13T15:00:10.000Z")) == CommandBook::FULL);
}

static std::vector<uint8_t> bytes(const std::string& s) { return std::vector<uint8_t>(s.begin(), s.end()); }

static std::vector<std::string> feed(LinkParser& p, const std::vector<uint8_t>& in) {
  std::vector<std::string> out;
  for (uint8_t b : in)
    if (p.feed(b)) out.push_back(std::string(1, (char)p.type()) + std::string((const char*)p.body(), p.length()));
  return out;
}

static void test_parser() {
  LinkParser p;
  feed(p, bytes("\r\nOK\r\n"));
  CHECK(p.flags & LinkParser::F_OK);
  p.flags = 0;
  feed(p, bytes("\r\nCONNECT\r\n\r\nOK\r\n"));
  CHECK((p.flags & LinkParser::F_CONNECT) && (p.flags & LinkParser::F_OK));
  p.flags = 0;
  auto got = feed(p, bytes("\r\nOK\r\n> \r\nRecv 23 bytes\r\n\r\nSEND OK\r\n"));   // реальний ESP-01
  CHECK(got.empty() && (p.flags & LinkParser::F_PROMPT) && (p.flags & LinkParser::F_SENT));

  const std::vector<uint8_t> connack = {0x20, 0x02, 0x00, 0x00}, puback = {0x40, 0x02, 0x00, 0x07};
  got = feed(p, connack);                                 // SimulIDE: байти TCP без префікса
  CHECK(got.size() == 1 && (uint8_t)got[0][0] == 0x20);
  got = feed(p, puback);
  CHECK(got.size() == 1 && got[0][2] == 7);

  std::vector<uint8_t> ipd = bytes("\r\n+IPD,8:");         // реальний ESP-01
  ipd.insert(ipd.end(), connack.begin(), connack.end());
  ipd.insert(ipd.end(), puback.begin(), puback.end());
  got = feed(p, ipd);
  CHECK(got.size() == 2);

  std::vector<uint8_t> split = bytes("\r\n+IPD,2:");       // пакет, розділений між двома +IPD
  split.push_back(0x40);
  split.push_back(0x02);
  auto tail = bytes("\r\n+IPD,2:");
  split.insert(split.end(), tail.begin(), tail.end());
  split.push_back(0x00);
  split.push_back(0x09);
  got = feed(p, split);
  CHECK(got.size() == 1 && got[0][2] == 9);

  auto cut = bytes("\r\nSEND O");                          // PUBACK обірвав відповідь модуля
  cut.insert(cut.end(), puback.begin(), puback.end());
  got = feed(p, cut);
  CHECK(got.size() == 1 && (uint8_t)got[0][0] == 0x40 && got[0][2] == 7);
  CHECK(feed(p, bytes("\r\nOK\r\n")).empty());

  p.flags = 0;
  std::vector<uint8_t> big = {0x30, 0xAC, 0x02};           // 300 байтів: пропускається цілком
  big.insert(big.end(), 300, 'x');
  auto after = bytes("\r\nOK\r\n");
  big.insert(big.end(), after.begin(), after.end());
  CHECK(feed(p, big).empty() && (p.flags & LinkParser::F_OK));
}

static void test_mqtt_encoding() {
  uint8_t b[340];
  uint16_t n = build_connect(b, "mailbox-23", "pzir/course/mailbox-23/status", "", "", 30);
  CHECK(b[0] == 0x10 && b[1] == n - 2 && b[9] == 0x2C);   // clean=0, will QoS1 retain
  n = build_connect(b, "mailbox-23", "pzir/course/mailbox-23/status", "u", "p", 30);
  CHECK(b[9] == 0xEC && b[1] == n - 2);
  n = build_subscribe(b, 5, "a/command", "a/time");
  CHECK(b[0] == 0x82 && b[1] == n - 2 && b[3] == 5 && b[n - 1] == 1);

  const char* topic = "t/x";
  uint16_t off = publish_offset(topic, 1), len;
  memset(b + off, 'z', 200);
  uint16_t start = finish_publish(b, topic, 200, 1, false, 0x0102, &len);
  CHECK(b[start] == 0x32 && b[start + 1] == ((207 & 0x7F) | 0x80) && b[start + 2] == 1 && len == 210);
  CHECK(start + len == off + 200);
  off = publish_offset(topic, 0);
  memcpy(b + off, "hi", 2);
  start = finish_publish(b, topic, 2, 0, false, 0, &len);
  CHECK(b[start] == 0x30 && b[start + 1] == 7 && len == 9 && b[start + len - 1] == 'i');
}

// JSON у тому вигляді, в якому його відправляє плата (найдовші можливі значення теж мають уміститись).
static int emit() {
  Stamp t;
  parse_iso("2026-12-13T15:00:00.000Z", &t);
  SensorEvent e = {4294967295u, 4294967295u, 1, 1};
  char buf[340 - 41];
  int n = build_telemetry(buf, sizeof buf, e, t.sec, t);
  if (n <= 0 || n >= (int)sizeof buf) return 1;
  std::puts(buf);
  Record r = {};
  std::memset(r.id, 'a', ID_MAX);
  r.status = ST_APPLIED;
  r.led = 1;
  r.exec_ms = 4294967295u;
  n = build_ack(buf, sizeof buf, r, t.sec, t);
  if (n <= 0 || n >= (int)sizeof buf) return 1;
  std::puts(buf);
  return 0;
}

int main(int argc, char** argv) {
  if (argc > 1 && std::string(argv[1]) == "--emit") return emit();
  test_debounce();
  test_time();
  test_clock();
  test_events();
  test_commands();
  test_parser();
  test_mqtt_encoding();
  std::printf("%d checks, %d failures\n", checks, failures);
  return failures ? 1 : 0;
}
