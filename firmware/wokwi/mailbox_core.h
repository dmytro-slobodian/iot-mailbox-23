#pragma once
// Платформо-незалежне ядро прошивки (варіант 23, «Поштова скринька»).
// Без Arduino API: цей файл компілюється й тестується на ПК (див. firmware/host_tests/test_core.cpp).
// Тут — усе, що можна перевірити без плати: дебаунс, кеш команд, розбір команди, час, UUID, формат JSON.

#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

namespace mbx {

// ---------------------------------------------------------------------------------------------
// 1. Дебаунс контакту. update() повертає true, коли СТАБІЛЬНИЙ стан змінився.
//    Стан вважається новим, лише якщо тримається >= stable_ms без перерв (відсікає брязкіт геркона).
// ---------------------------------------------------------------------------------------------
class Debouncer {
 public:
  explicit Debouncer(uint32_t stable_ms = 50) : stable_ms_(stable_ms) {}
  void reset(bool state, uint32_t now_ms) {
    stable_ = candidate_ = state;
    since_ = now_ms;
  }
  bool update(bool raw, uint32_t now_ms) {
    if (raw == stable_) {            // повернулись до стабільного значення — кандидата скасовано
      candidate_ = stable_;
      return false;
    }
    if (raw != candidate_) {         // новий кандидат: починаємо відлік
      candidate_ = raw;
      since_ = now_ms;
      return false;
    }
    if ((uint32_t)(now_ms - since_) >= stable_ms_) {   // арифметика без знаку витримує переповнення millis()
      stable_ = raw;
      return true;
    }
    return false;
  }
  bool state() const { return stable_; }

 private:
  uint32_t stable_ms_;
  bool stable_ = false;
  bool candidate_ = false;
  uint32_t since_ = 0;
};

// ---------------------------------------------------------------------------------------------
// 2. Кеш виконаних команд: повторний command_id не виконується вдруге, повертається попередній результат.
//    Кільцевий буфер у RAM (після перезапуску порожній — це задокументоване обмеження).
// ---------------------------------------------------------------------------------------------
enum Status : uint8_t { ST_NONE = 0, ST_APPLIED = 1, ST_REJECTED = 2, ST_EXPIRED = 3 };

inline const char* status_str(Status s) {
  switch (s) {
    case ST_APPLIED: return "applied";
    case ST_REJECTED: return "rejected";
    case ST_EXPIRED: return "expired";
    default: return "none";
  }
}

class CommandCache {
 public:
  static const int N = 8;
  static const size_t ID_MAX = 40;
  CommandCache() {
    memset(ids_, 0, sizeof(ids_));
    for (int i = 0; i < N; i++) st_[i] = ST_NONE;
  }
  Status lookup(const char* id) const {
    for (int i = 0; i < N; i++)
      if (st_[i] != ST_NONE && strncmp(ids_[i], id, ID_MAX) == 0) return st_[i];
    return ST_NONE;
  }
  void remember(const char* id, Status s) {
    strncpy(ids_[next_], id, ID_MAX);
    ids_[next_][ID_MAX] = '\0';
    st_[next_] = s;
    next_ = (uint8_t)((next_ + 1) % N);
  }

 private:
  char ids_[N][ID_MAX + 1];
  Status st_[N];
  uint8_t next_ = 0;
};

// ---------------------------------------------------------------------------------------------
// 3. Мінімальний розбір плоского JSON: "key":"string". Достатньо для команди, яку формує наш сервер.
//    Обмеження: значення без екранування (\\) і лапок; вкладені об'єкти не підтримуються.
// ---------------------------------------------------------------------------------------------
inline bool json_get_str(const char* json, const char* key, char* out, size_t out_size) {
  if (!json || !key || !out || out_size == 0) return false;
  char pat[48];
  int n = snprintf(pat, sizeof(pat), "\"%s\"", key);
  if (n <= 0 || n >= (int)sizeof(pat)) return false;
  const char* p = json;
  while ((p = strstr(p, pat)) != nullptr) {
    const char* q = p + n;
    while (*q == ' ') ++q;
    if (*q != ':') { p = p + 1; continue; }   // збіг усередині значення, а не ключ
    ++q;
    while (*q == ' ') ++q;
    if (*q != '"') return false;
    ++q;
    size_t len = 0;
    while (q[len] && q[len] != '"') {
      if (q[len] == '\\') return false;
      ++len;
    }
    if (q[len] != '"' || len + 1 > out_size) return false;
    memcpy(out, q, len);
    out[len] = '\0';
    return true;
  }
  return false;
}

// ---------------------------------------------------------------------------------------------
// 4. Час UTC <-> мілісекунди від епохи (алгоритми days_from_civil / civil_from_days, H. Hinnant).
// ---------------------------------------------------------------------------------------------
inline int64_t days_from_civil(int y, int m, int d) {
  y -= (m <= 2) ? 1 : 0;
  const int64_t era = (y >= 0 ? y : y - 399) / 400;
  const int64_t yoe = y - era * 400;
  const int64_t mp = (m > 2) ? (m - 3) : (m + 9);
  const int64_t doy = (153 * mp + 2) / 5 + d - 1;
  const int64_t doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
  return era * 146097 + doe - 719468;
}

inline void civil_from_days(int64_t z, int* y, int* m, int* d) {
  z += 719468;
  const int64_t era = (z >= 0 ? z : z - 146096) / 146097;
  const int64_t doe = z - era * 146097;
  const int64_t yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
  const int64_t doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
  const int64_t mp = (5 * doy + 2) / 153;
  *d = (int)(doy - (153 * mp + 2) / 5 + 1);
  *m = (int)(mp < 10 ? mp + 3 : mp - 9);
  *y = (int)(yoe + era * 400 + (*m <= 2 ? 1 : 0));
}

inline bool read_num(const char*& p, int digits, int* v) {
  int x = 0;
  for (int i = 0; i < digits; i++) {
    if (*p < '0' || *p > '9') return false;
    x = x * 10 + (*p - '0');
    ++p;
  }
  *v = x;
  return true;
}

inline bool is_leap(int y) { return (y % 4 == 0 && y % 100 != 0) || y % 400 == 0; }

// "YYYY-MM-DDTHH:MM:SS[.f{1,6}]Z" -> мс від 1970-01-01 UTC
inline bool parse_iso_utc_ms(const char* s, int64_t* out_ms) {
  if (!s || !out_ms) return false;
  int Y, M, D, h, mi, sec;
  const char* p = s;
  if (!read_num(p, 4, &Y) || *p++ != '-' || !read_num(p, 2, &M) || *p++ != '-' || !read_num(p, 2, &D) ||
      *p++ != 'T' || !read_num(p, 2, &h) || *p++ != ':' || !read_num(p, 2, &mi) || *p++ != ':' ||
      !read_num(p, 2, &sec))
    return false;
  int ms = 0;
  if (*p == '.') {
    ++p;
    int digits = 0, scale = 100;
    while (*p >= '0' && *p <= '9') {
      if (digits < 3) { ms += (*p - '0') * scale; scale /= 10; }   // зайві знаки відкидаємо
      ++digits;
      ++p;
    }
    if (digits < 1 || digits > 6) return false;
  }
  if (*p++ != 'Z' || *p != '\0') return false;
  static const int dim[12] = {31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31};
  if (M < 1 || M > 12 || D < 1 || h > 23 || mi > 59 || sec > 59) return false;
  if (D > dim[M - 1] + ((M == 2 && is_leap(Y)) ? 1 : 0)) return false;
  *out_ms = (days_from_civil(Y, M, D) * 86400LL + h * 3600LL + mi * 60LL + sec) * 1000LL + ms;
  return true;
}

// Записує "YYYY-MM-DDTHH:MM:SS.mmmZ" (24 символи + '\0'); n >= 25.
inline void format_iso_utc_ms(int64_t ms, char* out, size_t n) {
  int64_t secs = ms / 1000;
  int millis = (int)(ms % 1000);
  if (millis < 0) { millis += 1000; secs -= 1; }
  int64_t days = secs / 86400;
  int rem = (int)(secs % 86400);
  if (rem < 0) { rem += 86400; days -= 1; }
  int y, mo, d;
  civil_from_days(days, &y, &mo, &d);
  snprintf(out, n, "%04d-%02d-%02dT%02d:%02d:%02d.%03dZ", y, mo, d, rem / 3600, (rem % 3600) / 60, rem % 60, millis);
}

// ---------------------------------------------------------------------------------------------
// 5. UUID v4 з 16 випадкових байтів (esp_fill_random на платі). out: 36 символів + '\0'.
// ---------------------------------------------------------------------------------------------
inline void format_uuid_v4(const uint8_t rnd[16], char out[37]) {
  uint8_t b[16];
  memcpy(b, rnd, 16);
  b[6] = (uint8_t)((b[6] & 0x0F) | 0x40);   // версія 4
  b[8] = (uint8_t)((b[8] & 0x3F) | 0x80);   // варіант RFC 4122
  snprintf(out, 37, "%02x%02x%02x%02x-%02x%02x-%02x%02x-%02x%02x-%02x%02x%02x%02x%02x%02x", b[0], b[1], b[2], b[3],
           b[4], b[5], b[6], b[7], b[8], b[9], b[10], b[11], b[12], b[13], b[14], b[15]);
}

// ---------------------------------------------------------------------------------------------
// 6. Команда від сервера: розбір і рішення.
// ---------------------------------------------------------------------------------------------
enum class CmdAction : uint8_t { None, LedOn, LedOff };
enum class ParseResult : uint8_t { Ok, BadJson, BadId, BadAction, BadTime };

struct Command {
  char id[CommandCache::ID_MAX + 1];
  CmdAction action;
  int64_t expires_ms;
};

inline bool valid_command_id(const char* id) {
  size_t len = strlen(id);
  if (len < 1 || len > CommandCache::ID_MAX) return false;
  for (size_t i = 0; i < len; i++) {
    char c = id[i];
    bool ok = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == '-' || c == '_';
    if (!ok) return false;
  }
  return true;
}

// Для BadAction/BadTime поле id заповнене, action = None -> можна відповісти ACK "rejected".
// Для BadJson/BadId ідентифікатора немає — відповісти нічим, лише журнал.
inline ParseResult parse_command(const char* payload, Command* out) {
  out->id[0] = '\0';
  out->action = CmdAction::None;
  out->expires_ms = 0;
  if (!json_get_str(payload, "command_id", out->id, sizeof(out->id))) return ParseResult::BadJson;
  if (!valid_command_id(out->id)) { out->id[0] = '\0'; return ParseResult::BadId; }

  char act[16];
  if (!json_get_str(payload, "action", act, sizeof(act))) return ParseResult::BadAction;
  if (strcmp(act, "led_on") == 0) out->action = CmdAction::LedOn;
  else if (strcmp(act, "led_off") == 0) out->action = CmdAction::LedOff;
  else return ParseResult::BadAction;

  char exp[40];
  if (!json_get_str(payload, "expires_at", exp, sizeof(exp)) || !parse_iso_utc_ms(exp, &out->expires_ms)) {
    out->action = CmdAction::None;   // без перевіряного терміну дії команду не виконуємо
    return ParseResult::BadTime;
  }
  return ParseResult::Ok;
}

// Повертає статус для ACK. *apply = true лише коли дію треба виконати ЗАРАЗ (перший раз, не прострочено).
// ACK надсилається ПІСЛЯ застосування, а не до нього.
inline Status evaluate(CommandCache& cache, const Command& c, int64_t now_ms, bool* apply) {
  *apply = false;
  Status prev = cache.lookup(c.id);
  if (prev != ST_NONE) return prev;                 // дубль: без повторного виконання
  Status s;
  if (c.action == CmdAction::None) s = ST_REJECTED;
  else if (now_ms > c.expires_ms) s = ST_EXPIRED;
  else { s = ST_APPLIED; *apply = true; }
  cache.remember(c.id, s);
  return s;
}

// ---------------------------------------------------------------------------------------------
// 7. JSON-повідомлення (контракт schema_version = 1).
// ---------------------------------------------------------------------------------------------
inline int build_telemetry(char* buf, size_t n, const char* event_id, const char* device_id,
                           const char* observed_at, int value, uint32_t seq) {
  return snprintf(buf, n,
                  "{\"schema_version\":1,\"event_id\":\"%s\",\"device_id\":\"%s\",\"observed_at\":\"%s\","
                  "\"metric\":\"door_state\",\"value\":%d,\"unit\":\"state\",\"source\":\"simulated\",\"seq\":%lu}",
                  event_id, device_id, observed_at, value, (unsigned long)seq);
}

inline int build_ack(char* buf, size_t n, const char* device_id, const char* command_id, Status st,
                     const char* ack_at) {
  return snprintf(buf, n, "{\"command_id\":\"%s\",\"device_id\":\"%s\",\"status\":\"%s\",\"ack_at\":\"%s\"}",
                  command_id, device_id, status_str(st), ack_at);
}

// ---------------------------------------------------------------------------------------------
// 8. Черга подій на час відсутності зв'язку. Ідентифікатор і час події фіксуються У МОМЕНТ виявлення,
//    а не в момент відправки, тому після відновлення зв'язку сервер отримає правильний observed_at.
//    Переповнення: відкидається НАЙСТАРІША подія (лічильник dropped).
// ---------------------------------------------------------------------------------------------
struct PendingEvent {
  char id[37];
  int64_t t_ms;
  uint8_t value;      // 1 = відчинено, 0 = зачинено
  uint32_t seq;
};

class EventQueue {
 public:
  static const int N = 16;
  bool push(const PendingEvent& e) {   // true, якщо через переповнення відкинуто старішу подію
    bool dropped = false;
    if (count_ == N) {
      head_ = (uint8_t)((head_ + 1) % N);
      count_--;
      dropped_++;
      dropped = true;
    }
    buf_[(head_ + count_) % N] = e;
    count_++;
    return dropped;
  }
  bool peek(PendingEvent* out) const {
    if (count_ == 0) return false;
    *out = buf_[head_];
    return true;
  }
  void pop() {
    if (count_ == 0) return;
    head_ = (uint8_t)((head_ + 1) % N);
    count_--;
  }
  int size() const { return count_; }
  uint32_t dropped() const { return dropped_; }

 private:
  PendingEvent buf_[N];
  uint8_t head_ = 0;
  uint8_t count_ = 0;
  uint32_t dropped_ = 0;
};

}  // namespace mbx
