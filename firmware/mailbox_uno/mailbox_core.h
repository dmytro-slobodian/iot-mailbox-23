#pragma once
// Платформо-незалежне ядро прошивки Arduino Uno (варіант 23, «Поштова скринька»).
// Без Arduino API: компілюється й тестується на ПК (firmware/host_tests/test_uno_core.cpp).
//
// Обмеження ATmega328P (2 КБ SRAM): усі буфери статичні й фіксованого розміру,
// рядки-шаблони лежать у flash (PSTR), клас String не використовується.

#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#if defined(__AVR__)
#include <avr/pgmspace.h>
#else
#ifndef PSTR
#define PSTR(s) (s)
#endif
#define snprintf_P snprintf
#define strcmp_P strcmp
#define strncmp_P strncmp
#define strlen_P strlen
#define memcpy_P memcpy
#endif

namespace mbx {

// ---------------------------------------------------------------- дебаунс контакту геркона
// update() повертає true, коли СТАБІЛЬНИЙ стан змінився (тримається >= STABLE_MS).
class Debouncer {
 public:
  static const uint8_t STABLE_MS = 50;
  void reset(bool state) { stable_ = candidate_ = state; }
  bool update(bool raw, uint32_t now_ms) {
    if (raw == stable_) {
      candidate_ = stable_;
      return false;
    }
    if (raw != candidate_) {
      candidate_ = raw;
      since_ = now_ms;
      return false;
    }
    if ((uint32_t)(now_ms - since_) >= STABLE_MS) {   // без знаку: переживає переповнення millis()
      stable_ = raw;
      return true;
    }
    return false;
  }
  bool state() const { return stable_; }

 private:
  bool stable_ = false;
  bool candidate_ = false;
  uint32_t since_ = 0;
};

// ---------------------------------------------------------------- час UTC (секунди від 1970 + мс)
struct Stamp {
  uint32_t sec;
  uint16_t ms;
};

inline Stamp add_ms(Stamp t, int32_t delta) {
  int32_t s = delta / 1000;
  int32_t ms = (int32_t)t.ms + delta % 1000;
  if (ms < 0) { ms += 1000; --s; }
  if (ms >= 1000) { ms -= 1000; ++s; }
  t.sec += (uint32_t)s;
  t.ms = (uint16_t)ms;
  return t;
}

inline bool not_after(Stamp a, Stamp b) { return a.sec < b.sec || (a.sec == b.sec && a.ms <= b.ms); }

// алгоритми days_from_civil / civil_from_days (H. Hinnant)
inline int32_t days_from_civil(int32_t y, int32_t m, int32_t d) {
  y -= (m <= 2) ? 1 : 0;
  const int32_t era = y / 400;
  const int32_t yoe = y - era * 400;
  const int32_t mp = (m > 2) ? (m - 3) : (m + 9);
  const int32_t doy = (153 * mp + 2) / 5 + d - 1;
  const int32_t doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
  return era * 146097L + doe - 719468L;
}

inline void civil_from_days(int32_t z, int* y, int* m, int* d) {
  z += 719468L;
  const int32_t era = z / 146097L;
  const int32_t doe = z - era * 146097L;
  const int32_t yoe = (doe - doe / 1460 + doe / 36524L - doe / 146096L) / 365;
  const int32_t doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
  const int32_t mp = (5 * doy + 2) / 153;
  *d = (int)(doy - (153 * mp + 2) / 5 + 1);
  *m = (int)(mp < 10 ? mp + 3 : mp - 9);
  *y = (int)(yoe + era * 400 + (*m <= 2 ? 1 : 0));
}

inline bool read_num(const char*& p, uint8_t digits, int* v) {
  int x = 0;
  for (uint8_t i = 0; i < digits; i++) {
    if (*p < '0' || *p > '9') return false;
    x = x * 10 + (*p - '0');
    ++p;
  }
  *v = x;
  return true;
}

// "YYYY-MM-DDTHH:MM:SS[.f{1,6}]Z" -> Stamp
inline bool parse_iso(const char* s, Stamp* out) {
  int Y, M, D, h, mi, sec;
  const char* p = s;
  if (!read_num(p, 4, &Y) || *p++ != '-' || !read_num(p, 2, &M) || *p++ != '-' || !read_num(p, 2, &D) ||
      *p++ != 'T' || !read_num(p, 2, &h) || *p++ != ':' || !read_num(p, 2, &mi) || *p++ != ':' ||
      !read_num(p, 2, &sec))
    return false;
  int ms = 0;
  if (*p == '.') {
    ++p;
    uint8_t digits = 0;
    int scale = 100;
    while (*p >= '0' && *p <= '9') {
      if (digits < 3) { ms += (*p - '0') * scale; scale /= 10; }
      ++digits;
      ++p;
    }
    if (digits < 1 || digits > 6) return false;
  }
  if (*p++ != 'Z' || *p != '\0') return false;
  if (Y < 1970 || Y > 2105 || M < 1 || M > 12 || D < 1 || D > 31 || h > 23 || mi > 59 || sec > 59) return false;
  out->sec = (uint32_t)days_from_civil(Y, M, D) * 86400UL + (uint32_t)h * 3600UL + (uint32_t)mi * 60UL + sec;
  out->ms = (uint16_t)ms;
  return true;
}

// "YYYY-MM-DDTHH:MM:SS.mmmZ" (24 символи + '\0')
inline void format_iso(Stamp t, char out[25]) {
  const uint32_t rem = t.sec % 86400UL;
  int y, mo, d;
  civil_from_days((int32_t)(t.sec / 86400UL), &y, &mo, &d);
  snprintf_P(out, 25, PSTR("%04d-%02d-%02dT%02d:%02d:%02d.%03dZ"), y, mo, d, (int)(rem / 3600),
             (int)((rem % 3600) / 60), (int)(rem % 60), (int)t.ms);
}

// Годинник пристрою. ESP-01 не дає часу, тому його повідомляє сервер (обмін time_req -> time).
// boot — час першої синхронізації після ввімкнення: унікальний ідентифікатор запуску без запису в EEPROM.
class Clock {
 public:
  void sync(Stamp server, uint32_t sent_ms, uint32_t now_ms) {
    base_ = add_ms(server, (int32_t)((now_ms - sent_ms) / 2));   // половина часу запит-відповідь
    base_ms_ = now_ms;
    if (!synced_) boot_ = base_.sec;
    synced_ = true;
  }
  bool synced() const { return synced_; }
  uint32_t boot() const { return boot_; }
  Stamp at(uint32_t uptime_ms) const { return add_ms(base_, (int32_t)(uptime_ms - base_ms_)); }
  // Для телеметрії: повторна синхронізація не повинна «повернути час назад».
  Stamp at_monotonic(uint32_t uptime_ms) {
    Stamp s = at(uptime_ms);
    if (not_after(s, last_)) s = add_ms(last_, 1);
    last_ = s;
    return s;
  }

 private:
  Stamp base_ = {0, 0};
  Stamp last_ = {0, 0};
  uint32_t base_ms_ = 0;
  uint32_t boot_ = 0;
  bool synced_ = false;
};

// ---------------------------------------------------------------- черга подій давачів
// seq присвоюється в момент виявлення. Переповнення відкидає НАЙСТАРІШУ подію,
// і сервер бачить це як пропуск номерів.
struct SensorEvent {
  uint32_t uptime_ms;
  uint32_t seq;
  uint8_t sensor;   // 0 = slot, 1 = door
  uint8_t value;    // 1 = відчинено
};

class EventQueue {
 public:
  static const uint8_t N = 8;
  void push(uint8_t sensor, uint8_t value, uint32_t uptime_ms) {
    if (count_ == N) {
      head_ = (uint8_t)((head_ + 1) % N);
      --count_;
      ++dropped_;
    }
    SensorEvent& e = buf_[(head_ + count_) % N];
    e.uptime_ms = uptime_ms;
    e.seq = ++seq_;
    e.sensor = sensor;
    e.value = value;
    ++count_;
  }
  bool pop(SensorEvent* out) {
    if (!count_) return false;
    *out = buf_[head_];
    head_ = (uint8_t)((head_ + 1) % N);
    --count_;
    return true;
  }
  uint8_t size() const { return count_; }
  uint16_t dropped() const { return dropped_; }

 private:
  SensorEvent buf_[N];
  uint32_t seq_ = 0;
  uint16_t dropped_ = 0;
  uint8_t head_ = 0;
  uint8_t count_ = 0;
};

// ---------------------------------------------------------------- плоский JSON
// Пошук "key": і повернення вказівника на значення. Вкладені об'єкти не підтримуються.
inline const char* json_value(const char* json, const char* key) {
  const size_t klen = strlen(key);
  for (const char* p = json; (p = strchr(p, '"')) != nullptr; ++p) {
    if (strncmp(p + 1, key, klen) != 0 || p[1 + klen] != '"') continue;
    const char* q = p + klen + 2;
    while (*q == ' ') ++q;
    if (*q != ':') continue;          // збіг усередині значення, а не ключ
    ++q;
    while (*q == ' ') ++q;
    return q;
  }
  return nullptr;
}

inline bool json_str(const char* json, const char* key, char* out, size_t out_size) {
  const char* q = json_value(json, key);
  if (!q || *q++ != '"') return false;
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

inline bool json_u32(const char* json, const char* key, uint32_t* out) {
  const char* q = json_value(json, key);
  if (!q || *q < '0' || *q > '9') return false;
  uint32_t v = 0;
  while (*q >= '0' && *q <= '9') v = v * 10 + (uint32_t)(*q++ - '0');
  *out = v;
  return true;
}

// ---------------------------------------------------------------- команди
const uint8_t ID_MAX = 40;
enum Action : uint8_t { ACT_NONE = 0, ACT_ON = 1, ACT_OFF = 2 };
enum Status : uint8_t { ST_PENDING = 0, ST_APPLIED = 1, ST_REJECTED = 2, ST_EXPIRED = 3 };

struct Command {
  char id[ID_MAX + 1];
  Action action;
  Stamp expires;
};

inline bool valid_command_id(const char* id) {
  if (!*id) return false;
  for (; *id; ++id) {
    const char c = *id;
    if (!((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == '-' || c == '_'))
      return false;
  }
  return true;
}

// false — ідентифікатора немає, відповісти нічим. ACT_NONE — команду треба відхилити (rejected).
inline bool parse_command(const char* json, Command* out) {
  if (!json_str(json, "command_id", out->id, sizeof(out->id)) || !valid_command_id(out->id)) return false;
  out->action = ACT_NONE;
  out->expires = {0, 0};
  char buf[32];
  if (!json_str(json, "expires_at", buf, sizeof(buf)) || !parse_iso(buf, &out->expires)) return true;
  if (!json_str(json, "action", buf, sizeof(buf))) return true;
  if (strcmp_P(buf, PSTR("led_on")) == 0) out->action = ACT_ON;
  else if (strcmp_P(buf, PSTR("led_off")) == 0) out->action = ACT_OFF;
  return true;
}

struct Record {
  char id[ID_MAX + 1];
  Action action;
  Status status;
  uint8_t led;            // фактичний стан виводу після виконання
  bool ack_pending;
  Stamp expires;
  uint32_t exec_ms;       // millis() у момент виконання
};

// Черга команд і водночас кеш виконаних: повторний command_id не виконується вдруге,
// а повертає попередній ACK. Записи йдуть по колу, тому порядок виконання = порядок отримання.
class CommandBook {
 public:
  static const uint8_t N = 6;
  enum Added : uint8_t { ADDED, DUPLICATE, FULL };
  CommandBook() { memset(rec_, 0, sizeof(rec_)); }

  Added add(const Command& c) {
    for (uint8_t i = 0; i < N; i++) {
      Record& r = rec_[i];
      if (r.id[0] && strcmp(r.id, c.id) == 0) {
        if (r.status != ST_PENDING) r.ack_pending = true;
        return DUPLICATE;
      }
    }
    Record& r = rec_[next_];
    if (r.id[0] && (r.status == ST_PENDING || r.ack_pending)) return FULL;   // не затираємо невиконане
    strcpy(r.id, c.id);
    r.action = c.action;
    r.status = ST_PENDING;
    r.led = 0;
    r.ack_pending = false;
    r.expires = c.expires;
    r.exec_ms = 0;
    next_ = (uint8_t)((next_ + 1) % N);
    return ADDED;
  }

  Record* next_to_execute() { return oldest(false); }
  Record* next_ack() { return oldest(true); }

  // Рішення щодо команди в момент виконання.
  static Status decide(const Record& r, Stamp now) {
    if (r.action == ACT_NONE) return ST_REJECTED;
    return not_after(now, r.expires) ? ST_APPLIED : ST_EXPIRED;
  }

 private:
  Record* oldest(bool ack) {
    for (uint8_t i = 0; i < N; i++) {
      Record& r = rec_[(next_ + i) % N];
      if (!r.id[0]) continue;
      if (ack ? r.ack_pending : r.status == ST_PENDING) return &r;
    }
    return nullptr;
  }
  Record rec_[N];
  uint8_t next_ = 0;
};

// ---------------------------------------------------------------- JSON-повідомлення (schema_version 2)
inline int build_telemetry(char* buf, size_t n, const SensorEvent& e, uint32_t boot, Stamp observed) {
  char ts[25], sensor[5];
  format_iso(observed, ts);
  strcpy(sensor, e.sensor ? "door" : "slot");
  // event_id виводиться з (boot, seq): повтор доставки має той самий ідентифікатор
  return snprintf_P(
      buf, n,
      PSTR("{\"schema_version\":2,\"event_id\":\"%08lx-0023-4000-8000-0000%08lx\",\"device_id\":\"mailbox-23\","
           "\"sensor\":\"%s\",\"observed_at\":\"%s\",\"metric\":\"contact_state\",\"value\":%d,\"unit\":\"state\","
           "\"source\":\"simulated\",\"boot\":%lu,\"seq\":%lu,\"uptime_ms\":%lu}"),
      (unsigned long)boot, (unsigned long)e.seq, sensor, ts, (int)e.value, (unsigned long)boot,
      (unsigned long)e.seq, (unsigned long)e.uptime_ms);
}

inline int build_ack(char* buf, size_t n, const Record& r, uint32_t boot, Stamp executed) {
  char ts[25], status[9];
  format_iso(executed, ts);
  strcpy(status, r.status == ST_APPLIED ? "applied" : r.status == ST_EXPIRED ? "expired" : "rejected");
  return snprintf_P(buf, n,
                    PSTR("{\"command_id\":\"%s\",\"device_id\":\"mailbox-23\",\"status\":\"%s\",\"boot\":%lu,"
                         "\"executed_at\":\"%s\",\"executed_uptime_ms\":%lu,\"led_state\":%d}"),
                    r.id, status, (unsigned long)boot, ts, (unsigned long)r.exec_ms, (int)r.led);
}

// ---------------------------------------------------------------- MQTT 3.1.1: кодування
inline uint16_t put_u16(uint8_t* p, uint16_t v) {
  p[0] = (uint8_t)(v >> 8);
  p[1] = (uint8_t)(v & 0xFF);
  return 2;
}

inline uint16_t put_str(uint8_t* p, const char* s) {
  const uint16_t len = (uint16_t)strlen(s);
  put_u16(p, len);
  memcpy(p + 2, s, len);
  return (uint16_t)(len + 2);
}

inline uint16_t put_str_P(uint8_t* p, const char* s) {
  const uint16_t len = (uint16_t)strlen_P(s);
  put_u16(p, len);
  memcpy_P(p + 2, s, len);
  return (uint16_t)(len + 2);
}

// Записує фіксований заголовок (тип + remaining length) і повертає його довжину (2 або 3).
inline uint8_t put_header(uint8_t* p, uint8_t type, uint16_t remaining) {
  p[0] = type;
  if (remaining < 128) {
    p[1] = (uint8_t)remaining;
    return 2;
  }
  p[1] = (uint8_t)((remaining & 0x7F) | 0x80);
  p[2] = (uint8_t)(remaining >> 7);
  return 3;
}

// Скільки місця залишити в буфері перед payload, щоб дописати заголовок і тему без копіювання.
inline uint16_t publish_offset(const char* topic_P, uint8_t qos) {
  return (uint16_t)(3 + 2 + strlen_P(topic_P) + (qos ? 2 : 0));
}

// payload уже лежить у buf + publish_offset(). Повертає індекс першого байта пакета; *len — довжина пакета.
inline uint16_t finish_publish(uint8_t* buf, const char* topic_P, uint16_t payload_len, uint8_t qos, bool retain,
                               uint16_t id, uint16_t* len) {
  const uint16_t tlen = (uint16_t)strlen_P(topic_P);
  const uint16_t remaining = (uint16_t)(2 + tlen + (qos ? 2 : 0) + payload_len);
  const uint8_t type = (uint8_t)(0x30 | (qos << 1) | (retain ? 1 : 0));
  const uint16_t hlen = remaining < 128 ? 2 : 3;
  const uint16_t start = (uint16_t)(3 - hlen);
  put_header(buf + start, type, remaining);
  put_str_P(buf + start + hlen, topic_P);
  if (qos) put_u16(buf + start + hlen + 2 + tlen, id);
  *len = (uint16_t)(hlen + remaining);
  return start;
}

// CONNECT: clean session = 0, Last Will "offline" (QoS 1, retain). buf >= 160 байтів.
inline uint16_t build_connect(uint8_t* buf, const char* client_id, const char* will_topic_P, const char* user,
                              const char* pass, uint16_t keepalive_s) {
  const bool auth = user && *user;
  uint8_t flags = 0x04 | 0x08 | 0x20;                 // will, will QoS 1, will retain
  if (auth) flags |= 0x80 | 0x40;
  uint16_t remaining = (uint16_t)(10 + 2 + strlen(client_id) + 2 + strlen_P(will_topic_P) + 2 + 7);
  if (auth) remaining = (uint16_t)(remaining + 2 + strlen(user) + 2 + strlen(pass));
  uint16_t at = put_header(buf, 0x10, remaining);
  at += put_str(buf + at, "MQTT");
  buf[at++] = 4;                                      // рівень протоколу 3.1.1
  buf[at++] = flags;
  at += put_u16(buf + at, keepalive_s);
  at += put_str(buf + at, client_id);
  at += put_str_P(buf + at, will_topic_P);
  at += put_str(buf + at, "offline");
  if (auth) {
    at += put_str(buf + at, user);
    at += put_str(buf + at, pass);
  }
  return at;
}

// SUBSCRIBE на дві теми з QoS 1.
inline uint16_t build_subscribe(uint8_t* buf, uint16_t id, const char* topic1_P, const char* topic2_P) {
  const uint16_t remaining = (uint16_t)(2 + 2 + strlen_P(topic1_P) + 1 + 2 + strlen_P(topic2_P) + 1);
  uint16_t at = put_header(buf, 0x82, remaining);
  at += put_u16(buf + at, id);
  at += put_str_P(buf + at, topic1_P);
  buf[at++] = 1;
  at += put_str_P(buf + at, topic2_P);
  buf[at++] = 1;
  return at;
}

// ---------------------------------------------------------------- розбір потоку від ESP-01
// В одному UART ідуть і текстові відповіді AT, і байти TCP. Реальний ESP-01 передає дані як
// "+IPD,<n>:<байти>", модуль SimulIDE — без префікса. Підтримуються обидва варіанти.
class LinkParser {
 public:
  enum Flag : uint8_t { F_OK = 1, F_ERROR = 2, F_PROMPT = 4, F_SENT = 8, F_CONNECT = 16, F_CLOSED = 32 };
  static const uint16_t BODY_MAX = 200;
  uint8_t flags = 0;

  // true — прийнято повний MQTT-пакет: type(), body(), length().
  bool feed(uint8_t c) {
    if (ipd_left_) {
      --ipd_left_;
      return packet_byte(c);
    }
    if (state_ != IDLE && raw_) return packet_byte(c);
    if (line_len_ == 0 && packet_start(c)) {
      state_ = IDLE;
      raw_ = true;
      return packet_byte(c);
    }
    if (puback_in_text(c)) return true;
    text_byte(c);
    return false;
  }
  void reset() {
    state_ = IDLE;
    line_len_ = 0;
    ipd_left_ = 0;
    tail_[0] = tail_[1] = tail_[2] = 0;
    flags = 0;
  }
  bool in_packet() const { return state_ != IDLE; }
  uint8_t type() const { return type_; }
  const uint8_t* body() const { return body_; }
  uint16_t length() const { return len_; }

 private:
  enum State : uint8_t { IDLE, LEN1, LEN2, BODY };

  static bool packet_start(uint8_t c) {
    return c == 0x20 || (c >= 0x30 && c <= 0x33) || c == 0x3A || c == 0x3B || c == 0x40 || c == 0x90 || c == 0xD0;
  }

  bool packet_byte(uint8_t c) {
    switch (state_) {
      case IDLE:
        if (!packet_start(c)) return false;
        type_ = c;
        state_ = LEN1;
        return false;
      case LEN1:
        len_ = c & 0x7F;
        if (c & 0x80) { state_ = LEN2; return false; }
        return length_done();
      case LEN2:
        if (c & 0x80) { state_ = IDLE; return false; }   // пакет більший за 16 КБ нам не потрібен
        len_ = (uint16_t)(len_ + ((uint16_t)c << 7));
        return length_done();
      case BODY:
        if (got_ < BODY_MAX) body_[got_] = c;
        if (++got_ < len_) return false;
        state_ = IDLE;
        if (len_ > BODY_MAX) return false;              // завеликий пакет пропускаємо цілком
        return true;
    }
    return false;
  }

  bool length_done() {
    // перевірка довжини відсікає випадковий текст, схожий на заголовок пакета
    const uint8_t kind = type_ & 0xF0;
    if (((kind == 0x20 || kind == 0x40) && len_ != 2) || (kind == 0x90 && len_ < 3) || (kind == 0xD0 && len_ != 0)) {
      state_ = IDLE;
      return false;
    }
    got_ = 0;
    if (len_ == 0) { state_ = IDLE; return true; }
    state_ = BODY;
    return false;
  }

  // PUBACK, що обірвав текст модуля ("SEND O" + 40 02 idH idL). Ці два байти поспіль у тексті AT не бувають.
  bool puback_in_text(uint8_t c) {
    const bool found = tail_[0] == 0x40 && tail_[1] == 0x02;
    if (found) {
      type_ = 0x40;
      len_ = 2;
      body_[0] = tail_[2];
      body_[1] = c;
      tail_[0] = 0;
    } else {
      tail_[0] = tail_[1];
      tail_[1] = tail_[2];
      tail_[2] = c;
    }
    return found;
  }

  void text_byte(uint8_t c) {
    if (c == '\r') return;
    if (c == '\n') {
      end_line();
      line_len_ = 0;
      return;
    }
    if (c == '>' && line_len_ == 0) flags |= F_PROMPT;
    if (line_len_ < sizeof(line_) - 1) line_[line_len_++] = (char)c;
    if (c == ':' && line_len_ > 5 && strncmp_P(line_, PSTR("+IPD,"), 5) == 0) {
      line_[line_len_] = '\0';
      uint16_t n = 0;
      for (uint8_t i = 5; line_[i] >= '0' && line_[i] <= '9'; i++) n = (uint16_t)(n * 10 + (line_[i] - '0'));
      ipd_left_ = n;
      raw_ = false;
      line_len_ = 0;
    }
  }

  void end_line() {
    line_[line_len_] = '\0';
    if (strcmp_P(line_, PSTR("OK")) == 0) flags |= F_OK;
    else if (strcmp_P(line_, PSTR("SEND OK")) == 0) flags |= F_SENT;
    else if (strcmp_P(line_, PSTR("ERROR")) == 0 || strcmp_P(line_, PSTR("FAIL")) == 0 ||
             strcmp_P(line_, PSTR("SEND FAIL")) == 0) flags |= F_ERROR;
    else if (strcmp_P(line_, PSTR("CONNECT")) == 0 || strcmp_P(line_, PSTR("ALREADY CONNECTED")) == 0) flags |= F_CONNECT;
    else if (strcmp_P(line_, PSTR("CLOSED")) == 0) flags |= F_CLOSED;
  }

  uint8_t body_[BODY_MAX + 1];
  char line_[24];
  uint8_t tail_[3] = {0, 0, 0};
  uint16_t len_ = 0;
  uint16_t got_ = 0;
  uint16_t ipd_left_ = 0;
  uint8_t line_len_ = 0;
  uint8_t type_ = 0;
  State state_ = IDLE;
  bool raw_ = true;
};

}  // namespace mbx
