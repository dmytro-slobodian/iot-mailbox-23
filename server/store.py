"""Сховище на SQLite: історія подій, стан пристрою, команди, інциденти, відхилені повідомлення.

Усі запити параметризовані. Запис події + зміна стану + створення команди виконуються
в одній транзакції (BEGIN IMMEDIATE), тому після збою не лишається "подія є, стану немає".
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any, Iterator

from .contract import Event, parse_utc, to_iso
from .policy import DoorState

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS events (
  event_id TEXT PRIMARY KEY,                       -- ключ ідемпотентності
  device_id TEXT NOT NULL,
  observed_at TEXT NOT NULL,                       -- UTC, час пристрою
  received_at TEXT NOT NULL,                       -- UTC, час сервера
  metric TEXT NOT NULL,
  value REAL NOT NULL,
  unit TEXT NOT NULL,
  source TEXT NOT NULL,
  seq INTEGER NOT NULL,
  late INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS events_device_time ON events(device_id, observed_at);

CREATE TABLE IF NOT EXISTS commands (
  command_id TEXT PRIMARY KEY,
  device_id TEXT NOT NULL,
  action TEXT NOT NULL,
  status TEXT NOT NULL,                            -- created|sent|applied|rejected|expired|unknown
  issued_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  ack_at TEXT,
  sent_at TEXT,
  origin TEXT NOT NULL,                            -- auto:mail_event | auto:resync | api
  trigger_event_id TEXT
);
CREATE INDEX IF NOT EXISTS commands_status ON commands(status);

CREATE TABLE IF NOT EXISTS device_state (
  device_id TEXT PRIMARY KEY,
  door TEXT NOT NULL,
  opened_at TEXT,
  last_observed_at TEXT,
  left_open_notified INTEGER NOT NULL DEFAULT 0,
  mail_count INTEGER NOT NULL DEFAULT 0,
  mail_waiting INTEGER NOT NULL DEFAULT 0,
  online INTEGER,                                  -- NULL = невідомо
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS incidents (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  device_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  at TEXT NOT NULL,
  event_id TEXT,
  detail TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rejections (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  received_at TEXT NOT NULL,
  device_id TEXT,
  topic TEXT NOT NULL,
  kind TEXT NOT NULL,
  reason TEXT NOT NULL,
  detail TEXT NOT NULL
);
"""

FINAL_COMMAND_STATUSES = ("applied", "rejected", "expired")


def _jsonable(obj: Any) -> Any:
    if isinstance(obj, datetime):
        return to_iso(obj)
    if isinstance(obj, dict):
        return {k: _jsonable(v) for k, v in obj.items()}
    return obj


class Store:
    def __init__(self, path: str):
        self._conn = sqlite3.connect(path, timeout=5, isolation_level=None, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._conn.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def _all(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, args).fetchall()

    def _one(self, sql: str, args: tuple = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, args).fetchone()

    # ------------------------------------------------------------------ події
    def event_exists(self, event_id: str) -> bool:
        return self._one("SELECT 1 FROM events WHERE event_id=?", (event_id,)) is not None

    def insert_event(self, ev: Event, received_at: datetime, late: bool) -> None:
        self._conn.execute(
            "INSERT INTO events(event_id,device_id,observed_at,received_at,metric,value,unit,source,seq,late)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (ev.event_id, ev.device_id, to_iso(ev.observed_at), to_iso(received_at), ev.metric,
             float(ev.value), ev.unit, ev.source, ev.seq, int(late)),
        )

    def latest_event(self, device_id: str) -> dict | None:
        row = self._one(
            "SELECT * FROM events WHERE device_id=? ORDER BY observed_at DESC, rowid DESC LIMIT 1", (device_id,)
        )
        return self._event_row(row) if row else None

    def clock_offset(self, device_id: str) -> timedelta:
        """На скільки час сервера випереджає годинник пристрою: received_at - observed_at останньої події."""
        row = self._one("SELECT observed_at, received_at FROM events WHERE device_id=? "
                        "ORDER BY observed_at DESC, rowid DESC LIMIT 1", (device_id,))
        if row is None:
            return timedelta(0)
        return parse_utc(row["received_at"]) - parse_utc(row["observed_at"])

    def events(self, device_id: str, limit: int) -> list[dict]:
        rows = self._all(
            "SELECT * FROM events WHERE device_id=? ORDER BY observed_at DESC, rowid DESC LIMIT ?",
            (device_id, limit),
        )
        return [self._event_row(r) for r in reversed(rows)]  # у хронологічному порядку

    @staticmethod
    def _event_row(r: sqlite3.Row) -> dict:
        d = dict(r)
        d["value"] = int(d["value"]) if float(d["value"]).is_integer() else d["value"]
        d["late"] = bool(d["late"])
        return d

    def count_events(self, device_id: str | None = None) -> int:
        if device_id is None:
            return self._one("SELECT COUNT(*) c FROM events")["c"]
        return self._one("SELECT COUNT(*) c FROM events WHERE device_id=?", (device_id,))["c"]

    # ------------------------------------------------------------------ стан
    def get_state(self, device_id: str) -> DoorState:
        r = self._one("SELECT * FROM device_state WHERE device_id=?", (device_id,))
        if r is None:
            return DoorState()
        return DoorState(
            door=r["door"],
            opened_at=parse_utc(r["opened_at"]) if r["opened_at"] else None,
            last_observed_at=parse_utc(r["last_observed_at"]) if r["last_observed_at"] else None,
            left_open_notified=bool(r["left_open_notified"]),
            mail_count=r["mail_count"],
        )

    def save_state(self, device_id: str, st: DoorState, now: datetime) -> None:
        self._conn.execute(
            "INSERT INTO device_state(device_id,door,opened_at,last_observed_at,left_open_notified,mail_count,updated_at)"
            " VALUES(?,?,?,?,?,?,?)"
            " ON CONFLICT(device_id) DO UPDATE SET door=excluded.door, opened_at=excluded.opened_at,"
            " last_observed_at=excluded.last_observed_at, left_open_notified=excluded.left_open_notified,"
            " mail_count=excluded.mail_count, updated_at=excluded.updated_at",
            (device_id, st.door, to_iso(st.opened_at) if st.opened_at else None,
             to_iso(st.last_observed_at) if st.last_observed_at else None,
             int(st.left_open_notified), st.mail_count, to_iso(now)),
        )

    def device_ids(self) -> list[str]:
        return [r["device_id"] for r in self._all("SELECT device_id FROM device_state")]

    def flags(self, device_id: str) -> dict:
        r = self._one("SELECT mail_waiting, online, updated_at FROM device_state WHERE device_id=?", (device_id,))
        if r is None:
            return {"mail_waiting": False, "online": None, "updated_at": None}
        return {"mail_waiting": bool(r["mail_waiting"]), "online": None if r["online"] is None else bool(r["online"]),
                "updated_at": r["updated_at"]}

    def _ensure_device(self, device_id: str, now: datetime) -> None:
        self._conn.execute(
            "INSERT OR IGNORE INTO device_state(device_id,door,updated_at) VALUES(?, 'unknown', ?)",
            (device_id, to_iso(now)),
        )

    def set_mail_waiting(self, device_id: str, value: bool, now: datetime) -> None:
        self._ensure_device(device_id, now)
        self._conn.execute("UPDATE device_state SET mail_waiting=? WHERE device_id=?", (int(value), device_id))

    def set_online(self, device_id: str, online: bool, now: datetime) -> bool | None:
        """Повертає попереднє значення online (None/True/False)."""
        self._ensure_device(device_id, now)
        prev = self._one("SELECT online FROM device_state WHERE device_id=?", (device_id,))["online"]
        self._conn.execute("UPDATE device_state SET online=? WHERE device_id=?", (int(online), device_id))
        return None if prev is None else bool(prev)

    # ------------------------------------------------------------- інциденти
    def add_incident(self, device_id: str, kind: str, at: datetime, event_id: str | None, detail: dict) -> None:
        self._conn.execute(
            "INSERT INTO incidents(device_id,kind,at,event_id,detail) VALUES(?,?,?,?,?)",
            (device_id, kind, to_iso(at), event_id, json.dumps(_jsonable(detail), ensure_ascii=False)),
        )

    def incidents(self, device_id: str, limit: int) -> list[dict]:
        rows = self._all("SELECT * FROM incidents WHERE device_id=? ORDER BY id DESC LIMIT ?", (device_id, limit))
        out = []
        for r in rows:
            d = dict(r)
            d["detail"] = json.loads(d["detail"])
            out.append(d)
        return out

    # ------------------------------------------------------------- відхилення
    def add_rejection(self, received_at: datetime, device_id: str | None, topic: str, kind: str,
                      reason: str, detail: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO rejections(received_at,device_id,topic,kind,reason,detail) VALUES(?,?,?,?,?,?)",
                (to_iso(received_at), device_id, topic[:200], kind, reason, detail[:300]),
            )

    def rejections(self, limit: int = 50) -> list[dict]:
        return [dict(r) for r in self._all("SELECT * FROM rejections ORDER BY id DESC LIMIT ?", (limit,))]

    # ----------------------------------------------------------------- команди
    def insert_command(self, device_id: str, cmd: dict, origin: str, trigger_event_id: str | None) -> None:
        self._conn.execute(
            "INSERT INTO commands(command_id,device_id,action,status,issued_at,expires_at,origin,trigger_event_id)"
            " VALUES(?,?,?,'created',?,?,?,?)",
            (cmd["command_id"], device_id, cmd["action"], cmd["issued_at"], cmd["expires_at"], origin, trigger_event_id),
        )

    def create_command(self, device_id: str, cmd: dict, origin: str, trigger_event_id: str | None = None) -> None:
        with self.tx():
            self.insert_command(device_id, cmd, origin, trigger_event_id)

    def get_command(self, command_id: str) -> dict | None:
        r = self._one("SELECT * FROM commands WHERE command_id=?", (command_id,))
        return dict(r) if r else None

    def commands(self, device_id: str, limit: int) -> list[dict]:
        rows = self._all("SELECT * FROM commands WHERE device_id=? ORDER BY issued_at DESC, rowid DESC LIMIT ?",
                         (device_id, limit))
        return [dict(r) for r in rows]

    def last_command(self, device_id: str) -> dict | None:
        r = self._one("SELECT * FROM commands WHERE device_id=? ORDER BY issued_at DESC, rowid DESC LIMIT 1",
                      (device_id,))
        return dict(r) if r else None

    def last_intent(self, device_id: str) -> dict | None:
        """Остання команда від правила або користувача (повтори auto:resync не враховуються)."""
        r = self._one("SELECT * FROM commands WHERE device_id=? AND origin<>'auto:resync' ORDER BY rowid DESC LIMIT 1",
                      (device_id,))
        return dict(r) if r else None

    def created_commands(self) -> list[dict]:
        return [dict(r) for r in self._all("SELECT * FROM commands WHERE status='created' ORDER BY issued_at, rowid")]

    def mark_sent(self, command_id: str, now: datetime) -> bool:
        with self.tx() as c:
            cur = c.execute("UPDATE commands SET status='sent', sent_at=? WHERE command_id=? AND status='created'",
                            (to_iso(now), command_id))
            return cur.rowcount == 1

    def expire_unsent(self, now: datetime) -> int:
        with self.tx() as c:
            return c.execute("UPDATE commands SET status='expired' WHERE status='created' AND expires_at<?",
                             (to_iso(now),)).rowcount

    def mark_unknown(self, now: datetime, grace_s: int) -> int:
        limit = to_iso(now - timedelta(seconds=grace_s))
        with self.tx() as c:
            return c.execute("UPDATE commands SET status='unknown' WHERE status='sent' AND expires_at<?",
                             (limit,)).rowcount

    def apply_ack(self, command_id: str, device_id: str, status: str, ack_at: datetime, now: datetime) -> str:
        """Повертає: ok | unknown_command | device_mismatch | duplicate_ack."""
        with self.tx() as c:
            row = c.execute("SELECT rowid AS rid, * FROM commands WHERE command_id=?", (command_id,)).fetchone()
            if row is None:
                return "unknown_command"
            if row["device_id"] != device_id:
                return "device_mismatch"
            if row["status"] in FINAL_COMMAND_STATUSES:
                return "duplicate_ack"
            # 'created' (збій між publish і mark_sent) та 'unknown' (запізнілий ACK) — не термінальні
            c.execute("UPDATE commands SET status=?, ack_at=? WHERE command_id=?",
                      (status, to_iso(ack_at), command_id))
            # Запізнілий ACK на led_off не скасовує пошту, що надійшла вже після цієї команди.
            newer_mail = c.execute(
                "SELECT 1 FROM commands WHERE device_id=? AND origin='auto:mail_event' AND rowid>? LIMIT 1",
                (device_id, row["rid"])).fetchone()
            if status == "applied" and row["action"] == "led_off" and newer_mail is None:
                self._ensure_device(device_id, now)
                c.execute("UPDATE device_state SET mail_waiting=0 WHERE device_id=?", (device_id,))
            return "ok"
