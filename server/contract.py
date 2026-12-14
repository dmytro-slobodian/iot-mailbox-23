"""Контракт повідомлень: перевірка телеметрії, ACK і формування команд.

Усі перевірки виконуються ДО того, як подія потрапляє в правило або БД.
Помилка валідації -> ContractError(reason, detail); причина записується в таблицю rejections.
"""
from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

UTC = timezone.utc

MAX_PAYLOAD_BYTES = 1024
SCHEMA_VERSION = 2

DEVICE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,31}$")
COMMAND_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z$")
UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)

EVENT_KEYS = frozenset({
    "schema_version", "event_id", "device_id", "sensor", "observed_at", "metric", "value", "unit", "source",
    "boot", "seq", "uptime_ms",
})
ACK_KEYS = frozenset(
    {"command_id", "device_id", "status", "boot", "executed_at", "executed_uptime_ms", "led_state"}
)

# Два геркони MC-38: на щілині для листів (пошта надійшла) і на дверцятах видачі (пошту забрали).
SENSOR_SLOT, SENSOR_DOOR = "slot", "door"
SENSORS = (SENSOR_SLOT, SENSOR_DOOR)

ALLOWED_METRIC = "contact_state"   # value: 1 = відчинено (open), 0 = зачинено (closed)
ALLOWED_UNIT = "state"
ALLOWED_SOURCES = frozenset({"simulated", "sensor"})
ALLOWED_ACTIONS = frozenset({"led_on", "led_off"})
ALLOWED_ACK_STATUS = frozenset({"applied", "rejected", "expired"})
TOPIC_KINDS = ("telemetry", "ack", "status", "command", "time_req", "time")


class ContractError(Exception):
    """Порушення контракту. `reason` — стабільний код для журналу й тестів."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class Event:
    event_id: str
    device_id: str
    observed_at: datetime
    metric: str
    value: int
    unit: str
    source: str
    sensor: str
    boot: int          # ідентифікатор запуску: час першої синхронізації годинника пристрою
    seq: int           # наскрізний номер повідомлення в межах одного запуску
    uptime_ms: int     # millis() у момент вимірювання


@dataclass(frozen=True)
class Ack:
    command_id: str
    device_id: str
    status: str
    boot: int
    executed_at: datetime       # момент виконання команди, а не відправлення ACK
    executed_uptime_ms: int     # millis() у момент виконання
    led_state: int              # фактичний стан виводу (digitalRead) після виконання


# --------------------------------------------------------------------------- час

def parse_utc(text: object, field: str = "time") -> datetime:
    """Суворий RFC 3339 у UTC: 2026-11-27T20:05:03.250Z (дробова частина необов'язкова)."""
    if not isinstance(text, str) or not TS_RE.match(text):
        raise ContractError("bad_time", f"{field} must be RFC3339 UTC with 'Z'")
    fmt = "%Y-%m-%dT%H:%M:%S.%fZ" if "." in text else "%Y-%m-%dT%H:%M:%SZ"
    try:
        return datetime.strptime(text, fmt).replace(tzinfo=UTC)
    except ValueError as exc:  # напр. місяць 13
        raise ContractError("bad_time", f"{field}: {exc}") from exc


def to_iso(dt: datetime) -> str:
    """Нормалізований вигляд із мілісекундами; рядки однакової довжини сортуються лексикографічно."""
    dt = dt.astimezone(UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


# ------------------------------------------------------------------------- теми

def topic_for(prefix: str, device_id: str, kind: str) -> str:
    return f"{prefix}/{device_id}/{kind}"


def parse_topic(prefix: str, topic: str) -> tuple[str, str]:
    m = re.fullmatch(re.escape(prefix) + r"/([^/]+)/(" + "|".join(TOPIC_KINDS) + ")", topic)
    if not m or not DEVICE_ID_RE.match(m.group(1)):
        raise ContractError("bad_topic", topic[:80])
    return m.group(1), m.group(2)


# --------------------------------------------------------------------------- JSON

def _no_duplicates(pairs: list[tuple[str, object]]) -> dict:
    out: dict = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate key {k}")
        out[k] = v
    return out


def _reject_constant(name: str) -> None:
    raise ValueError(f"constant {name} not allowed")


def load_object(payload: bytes) -> dict:
    if len(payload) > MAX_PAYLOAD_BYTES:
        raise ContractError("too_large", f"{len(payload)} bytes")
    try:
        data = json.loads(
            payload.decode("utf-8"), object_pairs_hook=_no_duplicates, parse_constant=_reject_constant
        )
    except (UnicodeDecodeError, ValueError) as exc:
        raise ContractError("bad_json", str(exc)[:120]) from exc
    if not isinstance(data, dict):
        raise ContractError("not_object")
    return data


def _is_int(v: object) -> bool:
    return type(v) is int  # bool і float відхиляються навмисно


def _uint32(data: dict, field: str) -> int:
    v = data[field]
    if not _is_int(v) or not 0 <= v <= 0xFFFFFFFF:
        raise ContractError(f"bad_{field}", repr(v)[:40])
    return v


# -------------------------------------------------------------------- телеметрія

def validate_event(
    topic_device: str,
    payload: bytes,
    now: datetime,
    *,
    reject_after_s: int = 3600,
    future_skew_s: int = 60,
) -> Event:
    data = load_object(payload)

    unknown = set(data) - EVENT_KEYS
    if unknown:
        raise ContractError("unknown_field", ",".join(sorted(unknown)))
    missing = EVENT_KEYS - set(data)
    if missing:
        raise ContractError("missing_field", ",".join(sorted(missing)))

    if data["schema_version"] != SCHEMA_VERSION or not _is_int(data["schema_version"]):
        raise ContractError("bad_schema_version", repr(data["schema_version"])[:20])

    event_id = data["event_id"]
    if not isinstance(event_id, str) or not UUID_RE.match(event_id):
        raise ContractError("bad_event_id")

    device_id = data["device_id"]
    if not isinstance(device_id, str) or not DEVICE_ID_RE.match(device_id):
        raise ContractError("bad_device_id")
    if device_id != topic_device:
        raise ContractError("device_mismatch", f"topic={topic_device} payload={device_id}")

    observed_at = parse_utc(data["observed_at"], "observed_at")

    if data["metric"] != ALLOWED_METRIC:
        raise ContractError("bad_metric", repr(data["metric"])[:40])
    value = data["value"]
    if not _is_int(value) or value not in (0, 1):
        raise ContractError("bad_value", repr(value)[:40])
    if data["unit"] != ALLOWED_UNIT:
        raise ContractError("bad_unit", repr(data["unit"])[:40])
    if data["source"] not in ALLOWED_SOURCES:
        raise ContractError("bad_source", repr(data["source"])[:40])
    sensor = data["sensor"]
    if sensor not in SENSORS:
        raise ContractError("bad_sensor", repr(sensor)[:40])
    boot, seq, uptime_ms = _uint32(data, "boot"), _uint32(data, "seq"), _uint32(data, "uptime_ms")

    age = (now - observed_at).total_seconds()
    if age > reject_after_s:
        raise ContractError("stale", f"age={age:.0f}s")
    if -age > future_skew_s:
        raise ContractError("future", f"ahead={-age:.0f}s")

    return Event(event_id, device_id, observed_at, ALLOWED_METRIC, value, ALLOWED_UNIT, data["source"],
                 sensor, boot, seq, uptime_ms)


# --------------------------------------------------------------------------- ACK

def validate_ack(topic_device: str, payload: bytes) -> Ack:
    data = load_object(payload)
    unknown = set(data) - ACK_KEYS
    if unknown:
        raise ContractError("unknown_field", ",".join(sorted(unknown)))
    missing = ACK_KEYS - set(data)
    if missing:
        raise ContractError("missing_field", ",".join(sorted(missing)))

    cid = data["command_id"]
    if not isinstance(cid, str) or not COMMAND_ID_RE.match(cid):
        raise ContractError("bad_command_id")
    device_id = data["device_id"]
    if not isinstance(device_id, str) or not DEVICE_ID_RE.match(device_id):
        raise ContractError("bad_device_id")
    if device_id != topic_device:
        raise ContractError("device_mismatch", f"topic={topic_device} payload={device_id}")
    if data["status"] not in ALLOWED_ACK_STATUS:
        raise ContractError("bad_status", repr(data["status"])[:40])
    led_state = data["led_state"]
    if not _is_int(led_state) or led_state not in (0, 1):
        raise ContractError("bad_led_state", repr(led_state)[:40])
    return Ack(cid, device_id, data["status"], _uint32(data, "boot"),
               parse_utc(data["executed_at"], "executed_at"), _uint32(data, "executed_uptime_ms"), led_state)


# ------------------------------------------------------------------------- час для пристрою

def time_reply(payload: bytes, now: datetime) -> str:
    """ESP-01 не дає пристрою часу: на запит {"t0": millis} сервер повертає t0 і свій UTC."""
    data = load_object(payload)
    if set(data) != {"t0"}:
        raise ContractError("bad_time_request")
    return json.dumps({"t0": _uint32(data, "t0"), "utc": to_iso(now)}, separators=(",", ":"))


# ------------------------------------------------------------------------ команда

def new_command(action: str, now: datetime, ttl_s: int) -> dict:
    if action not in ALLOWED_ACTIONS:
        raise ContractError("bad_action", action)
    return {
        "command_id": "cmd-" + uuid.uuid4().hex[:16],
        "action": action,
        "issued_at": to_iso(now),
        "expires_at": to_iso(now + timedelta(seconds=ttl_s)),
    }
