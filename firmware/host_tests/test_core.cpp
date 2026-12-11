// Тести ядра прошивки на ПК.  Збірка й запуск:
//   g++ -std=c++11 -Wall -Wextra -O0 -I../wokwi test_core.cpp -o test_core && ./test_core
#include <stdio.h>
#include <string.h>

#include "mailbox_core.h"

static int g_fail = 0, g_total = 0;
#define CHECK(cond)                                                              \
  do {                                                                           \
    g_total++;                                                                   \
    if (!(cond)) { g_fail++; printf("  FAIL %s:%d  %s\n", __FILE__, __LINE__, #cond); } \
  } while (0)
#define RUN(fn) do { printf("%s\n", #fn); fn(); } while (0)

using namespace mbx;

// ---- дебаунс -----------------------------------------------------------------------------
static void test_debounce_ignores_bounce_and_accepts_stable() {
  Debouncer d(50);
  d.reset(true, 0);                                   // зачинено
  bool changed = false;
  // 1..19 мс: брязкіт (значення чергуються щомілісекунди), далі повернення до "зачинено" до t=29
  for (uint32_t t = 1; t <= 29; t++) changed |= d.update(t < 20 ? (t % 2 == 0) : true, t);
  CHECK(!changed);
  CHECK(d.state() == true);
  // стабільне "відчинено" (false) з t=30: перемикання рівно через 50 мс стабільності
  changed = false;
  uint32_t fired_at = 0;
  for (uint32_t t = 30; t <= 200; t++) if (d.update(false, t)) { changed = true; fired_at = t; break; }
  CHECK(changed);
  CHECK(fired_at == 30 + 50);
  CHECK(d.state() == false);
}

static void test_debounce_short_glitch_is_dropped() {
  Debouncer d(50);
  d.reset(true, 0);
  bool any = false;
  for (uint32_t t = 10; t < 40; t++) any |= d.update(false, t);   // 30 мс імпульс
  for (uint32_t t = 40; t < 200; t++) any |= d.update(true, t);
  CHECK(!any);
  CHECK(d.state() == true);
}

static void test_debounce_survives_millis_overflow() {
  Debouncer d(50);
  uint32_t start = 0xFFFFFFF0u;
  d.reset(true, start);
  bool changed = false;
  for (uint32_t i = 0; i < 200 && !changed; i++) changed = d.update(false, start + i);   // перехід через 0
  CHECK(changed);
}

// ---- кеш команд і рішення ----------------------------------------------------------------
static void test_cache_ring_evicts_oldest() {
  CommandCache c;
  char id[16];
  for (int i = 0; i < CommandCache::N; i++) { snprintf(id, sizeof id, "cmd-%d", i); c.remember(id, ST_APPLIED); }
  CHECK(c.lookup("cmd-0") == ST_APPLIED);
  c.remember("cmd-new", ST_EXPIRED);                  // витісняє cmd-0
  CHECK(c.lookup("cmd-0") == ST_NONE);
  CHECK(c.lookup("cmd-1") == ST_APPLIED);
  CHECK(c.lookup("cmd-new") == ST_EXPIRED);
  CHECK(c.lookup("nope") == ST_NONE);
}

static const char* CMD_ON =
    "{\"command_id\":\"cmd-41\",\"action\":\"led_on\",\"issued_at\":\"2026-11-27T20:00:05.000Z\","
    "\"expires_at\":\"2026-11-27T20:00:15.000Z\"}";

static void test_parse_command_ok_and_variants() {
  Command c;
  CHECK(parse_command(CMD_ON, &c) == ParseResult::Ok);
  CHECK(strcmp(c.id, "cmd-41") == 0 && c.action == CmdAction::LedOn);
  int64_t exp;
  CHECK(parse_iso_utc_ms("2026-11-27T20:00:15.000Z", &exp) && c.expires_ms == exp);

  CHECK(parse_command("{\"command_id\":\"c1\",\"action\":\"led_off\",\"expires_at\":\"2026-11-27T20:00:15.5Z\"}", &c) == ParseResult::Ok);
  CHECK(c.action == CmdAction::LedOff);

  // невідома дія: id є, ACK "rejected" можливий
  CHECK(parse_command("{\"command_id\":\"c2\",\"action\":\"open_door\",\"expires_at\":\"2026-11-27T20:00:15Z\"}", &c) == ParseResult::BadAction);
  CHECK(strcmp(c.id, "c2") == 0 && c.action == CmdAction::None);
  // немає/зіпсований термін: не виконуємо
  CHECK(parse_command("{\"command_id\":\"c3\",\"action\":\"led_on\"}", &c) == ParseResult::BadTime);
  CHECK(c.action == CmdAction::None);
  CHECK(parse_command("{\"command_id\":\"c3\",\"action\":\"led_on\",\"expires_at\":\"yesterday\"}", &c) == ParseResult::BadTime);
  // немає id / недопустимі символи / сміття
  CHECK(parse_command("{\"action\":\"led_on\"}", &c) == ParseResult::BadJson);
  CHECK(parse_command("{\"command_id\":\"bad id!\",\"action\":\"led_on\"}", &c) == ParseResult::BadId);
  CHECK(c.id[0] == '\0');
  CHECK(parse_command("not json", &c) == ParseResult::BadJson);
  CHECK(parse_command("", &c) == ParseResult::BadJson);
  // занадто довгий id
  char longid[100];
  snprintf(longid, sizeof longid, "{\"command_id\":\"%0*d\",\"action\":\"led_on\"}", 60, 7);
  CHECK(parse_command(longid, &c) == ParseResult::BadJson);   // не вміщається в буфер id
}

static void test_evaluate_apply_duplicate_expired() {
  CommandCache cache;
  Command c;
  parse_command(CMD_ON, &c);
  int64_t t0;
  parse_iso_utc_ms("2026-11-27T20:00:06.000Z", &t0);
  bool apply;
  CHECK(evaluate(cache, c, t0, &apply) == ST_APPLIED && apply);          // перший раз: виконати
  CHECK(evaluate(cache, c, t0 + 100, &apply) == ST_APPLIED && !apply);   // дубль: без повторного виконання
  Command d;
  parse_command("{\"command_id\":\"cmd-42\",\"action\":\"led_on\",\"expires_at\":\"2026-11-27T20:00:15.000Z\"}", &d);
  int64_t late;
  parse_iso_utc_ms("2026-11-27T20:00:15.001Z", &late);                   // на 1 мс після терміну
  CHECK(evaluate(cache, d, late, &apply) == ST_EXPIRED && !apply);
  Command e;
  parse_command("{\"command_id\":\"cmd-43\",\"action\":\"led_on\",\"expires_at\":\"2026-11-27T20:00:15.000Z\"}", &e);
  int64_t edge;
  parse_iso_utc_ms("2026-11-27T20:00:15.000Z", &edge);                   // рівно в момент терміну: ще чинна
  CHECK(evaluate(cache, e, edge, &apply) == ST_APPLIED && apply);
  Command r;
  parse_command("{\"command_id\":\"cmd-44\",\"action\":\"blow_up\",\"expires_at\":\"2026-11-27T20:00:15.000Z\"}", &r);
  CHECK(evaluate(cache, r, t0, &apply) == ST_REJECTED && !apply);
}

// ---- JSON-розбір -------------------------------------------------------------------------
static void test_json_get_str_edge_cases() {
  char out[16];
  CHECK(json_get_str("{\"a\":\"x\",\"b\":\"yy\"}", "b", out, sizeof out) && strcmp(out, "yy") == 0);
  CHECK(json_get_str("{ \"a\" : \"x\" }", "a", out, sizeof out) && strcmp(out, "x") == 0);
  CHECK(!json_get_str("{\"a\":1}", "a", out, sizeof out));                         // не рядок
  CHECK(!json_get_str("{\"a\":\"x\\ny\"}", "a", out, sizeof out));                 // екранування не підтримуємо
  CHECK(!json_get_str("{\"a\":\"0123456789abcdefXYZ\"}", "a", out, sizeof out));   // не вміщається
  CHECK(!json_get_str("{\"a\":\"unterminated}", "a", out, sizeof out));
  // ключ, що зустрічається всередині значення, не плутається з ключем
  CHECK(json_get_str("{\"x\":\"\\\"a\\\"\",\"a\":\"ok\"}", "a", out, sizeof out) == false || strcmp(out, "ok") == 0);
  CHECK(json_get_str("{\"note\":\"a:b\",\"a\":\"ok\"}", "a", out, sizeof out) && strcmp(out, "ok") == 0);
}

// ---- час ---------------------------------------------------------------------------------
static void test_time_roundtrip_and_known_values() {
  int64_t ms;
  CHECK(parse_iso_utc_ms("1970-01-01T00:00:00Z", &ms) && ms == 0);
  CHECK(parse_iso_utc_ms("2000-03-01T00:00:00.000Z", &ms) && ms == 951868800000LL);        // еталонне значення
  CHECK(parse_iso_utc_ms("2026-11-27T20:05:03.250Z", &ms));
  char s[32];
  format_iso_utc_ms(ms, s, sizeof s);
  CHECK(strcmp(s, "2026-11-27T20:05:03.250Z") == 0);
  CHECK(parse_iso_utc_ms("2024-02-29T12:00:00Z", &ms));                                     // високосний
  format_iso_utc_ms(ms, s, sizeof s);
  CHECK(strcmp(s, "2024-02-29T12:00:00.000Z") == 0);
  CHECK(!parse_iso_utc_ms("2025-02-29T12:00:00Z", &ms));                                    // 2025 не високосний
  CHECK(!parse_iso_utc_ms("2026-13-01T00:00:00Z", &ms));
  CHECK(!parse_iso_utc_ms("2026-11-27T24:00:00Z", &ms));
  CHECK(!parse_iso_utc_ms("2026-11-27T20:00:00+02:00", &ms));
  CHECK(!parse_iso_utc_ms("2026-11-27 20:00:00Z", &ms));
  CHECK(!parse_iso_utc_ms("2026-11-27T20:00:00Zjunk", &ms));
  CHECK(!parse_iso_utc_ms("2026-11-27T20:00:00.Z", &ms));
  // 1 мс різниця зберігається
  int64_t a, b;
  parse_iso_utc_ms("2026-11-27T20:00:14.999Z", &a);
  parse_iso_utc_ms("2026-11-27T20:00:15.000Z", &b);
  CHECK(b - a == 1);
  for (int64_t t = 1700000000000LL; t < 1700000000000LL + 400LL * 86400000LL; t += 86400000LL * 7 + 1234) {
    char buf[32]; int64_t back;
    format_iso_utc_ms(t, buf, sizeof buf);
    CHECK(parse_iso_utc_ms(buf, &back) && back == t);
  }
}

// ---- UUID --------------------------------------------------------------------------------
static void test_uuid_v4_format() {
  uint8_t r[16];
  for (int i = 0; i < 16; i++) r[i] = (uint8_t)(0xFF - i * 7);
  char u[37];
  format_uuid_v4(r, u);
  CHECK(strlen(u) == 36);
  CHECK(u[8] == '-' && u[13] == '-' && u[18] == '-' && u[23] == '-');
  CHECK(u[14] == '4');                                              // версія
  CHECK(u[19] == '8' || u[19] == '9' || u[19] == 'a' || u[19] == 'b');   // варіант
  for (size_t i = 0; i < 36; i++) {
    if (i == 8 || i == 13 || i == 18 || i == 23) continue;
    CHECK((u[i] >= '0' && u[i] <= '9') || (u[i] >= 'a' && u[i] <= 'f'));
  }
}

// ---- JSON-повідомлення -------------------------------------------------------------------
static void test_build_messages_match_server_contract() {
  char buf[400];
  int n = build_telemetry(buf, sizeof buf, "a7b5e9d0-8f61-4e1f-9945-6b2f87fcb335", "mailbox-23",
                          "2026-11-27T20:05:03.250Z", 1, 7);
  CHECK(n > 0 && n < (int)sizeof buf);
  CHECK(strcmp(buf,
               "{\"schema_version\":1,\"event_id\":\"a7b5e9d0-8f61-4e1f-9945-6b2f87fcb335\",\"device_id\":\"mailbox-23\","
               "\"observed_at\":\"2026-11-27T20:05:03.250Z\",\"metric\":\"door_state\",\"value\":1,\"unit\":\"state\","
               "\"source\":\"simulated\",\"seq\":7}") == 0);
  n = build_ack(buf, sizeof buf, "mailbox-23", "cmd-41", ST_APPLIED, "2026-11-27T20:00:06.000Z");
  CHECK(strcmp(buf, "{\"command_id\":\"cmd-41\",\"device_id\":\"mailbox-23\",\"status\":\"applied\","
                    "\"ack_at\":\"2026-11-27T20:00:06.000Z\"}") == 0);
  char tiny[10];
  CHECK(build_telemetry(tiny, sizeof tiny, "a", "b", "c", 0, 0) >= (int)sizeof tiny);   // обрізання виявляється
}

// ---- черга подій -------------------------------------------------------------------------
static void test_event_queue_order_and_overflow() {
  EventQueue q;
  PendingEvent e{};
  for (int i = 0; i < EventQueue::N; i++) { e.seq = i; e.t_ms = 1000 + i; CHECK(!q.push(e)); }
  CHECK(q.size() == EventQueue::N);
  e.seq = 100;
  CHECK(q.push(e));                                  // переповнення: відкинуто найстарішу
  CHECK(q.dropped() == 1 && q.size() == EventQueue::N);
  PendingEvent out;
  CHECK(q.peek(&out) && out.seq == 1);               // події 0 більше немає
  q.pop();
  CHECK(q.peek(&out) && out.seq == 2);
  while (q.size() > 1) q.pop();
  CHECK(q.peek(&out) && out.seq == 100);             // порядок збережено
  q.pop();
  CHECK(!q.peek(&out) && q.size() == 0);
  q.pop();                                           // pop на порожній — безпечно
  CHECK(q.size() == 0);
}

int main() {
  RUN(test_debounce_ignores_bounce_and_accepts_stable);
  RUN(test_debounce_short_glitch_is_dropped);
  RUN(test_debounce_survives_millis_overflow);
  RUN(test_cache_ring_evicts_oldest);
  RUN(test_parse_command_ok_and_variants);
  RUN(test_evaluate_apply_duplicate_expired);
  RUN(test_json_get_str_edge_cases);
  RUN(test_time_roundtrip_and_known_values);
  RUN(test_uuid_v4_format);
  RUN(test_build_messages_match_server_contract);
  RUN(test_event_queue_order_and_overflow);
  printf("\nПеревірок: %d, помилок: %d\n", g_total, g_fail);
  return g_fail == 0 ? 0 : 1;
}
