"""Спільні тестові допоміжні засоби.

УВАГА: FakeAgent і FakeTransport — тестові двійники. Вони перевіряють логіку обробника,
але НЕ є джерелом доказів маршруту А: справжню телеметрію генерує прошивка Arduino Uno у SimulIDE.
"""
from __future__ import annotations

import json
import os
import tempfile
import uuid
from datetime import datetime, timedelta, timezone

from server.config import Config
from server.contract import to_iso
from server.processor import Processor
from server.store import Store

UTC = timezone.utc
T0 = datetime(2026, 11, 27, 20, 0, 0, tzinfo=UTC)
DEV = "mailbox-23"
TOPIC_T = f"pzir/course/{DEV}/telemetry"
TOPIC_A = f"pzir/course/{DEV}/ack"
TOPIC_S = f"pzir/course/{DEV}/status"


class Clock:
    def __init__(self, now: datetime = T0):
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> datetime:
        self.now += timedelta(seconds=seconds)
        return self.now


class FakeTransport:
    def __init__(self):
        self.sent: list[tuple[str, dict, int]] = []
        self.up = True
        self.replies: list[tuple[str, dict]] = []

    def reply(self, topic: str, payload: str) -> None:
        self.replies.append((topic, json.loads(payload)))

    def publish(self, topic: str, payload: str, qos: int) -> bool:
        if not self.up:
            return False
        self.sent.append((topic, json.loads(payload), qos))
        return True


def uptime_ms(t: datetime) -> int:
    """millis() двійника пристрою: відлік від запуску за добу до T0."""
    return int((t - T0).total_seconds() * 1000) + 86_400_000


def event_payload(t: datetime, value: int, seq: int = 0, *, device: str = DEV, event_id: str | None = None,
                  sensor: str = "slot", boot: int = 1, **over) -> bytes:
    body = {
        "schema_version": 2,
        "sensor": sensor,
        "boot": boot,
        "uptime_ms": uptime_ms(t),
        "event_id": event_id or str(uuid.uuid4()),
        "device_id": device,
        "observed_at": to_iso(t),
        "metric": "contact_state",
        "value": value,
        "unit": "state",
        "source": "simulated",
        "seq": seq,
    }
    body.update(over)
    return json.dumps(body).encode()


def ack_payload(command_id: str, status: str = "applied", *, device: str = DEV, t: datetime = T0,
                led: int = 0, boot: int = 1) -> bytes:
    return json.dumps({"command_id": command_id, "device_id": device, "status": status, "boot": boot,
                       "executed_at": to_iso(t), "executed_uptime_ms": uptime_ms(t), "led_state": led}).encode()


class FakeAgent:
    """Двійник агента на пристрої: перевіряє термін дії, не виконує повторно, ACK після застосування."""

    def __init__(self, device: str = DEV):
        self.device = device
        self.led = False
        self.cache: dict[str, str] = {}

    def on_command(self, payload: str, now: datetime) -> bytes | None:
        cmd = json.loads(payload)
        cid = cmd["command_id"]
        if cid in self.cache:                      # дубль: повертаємо попередній результат
            return ack_payload(cid, self.cache[cid], device=self.device, t=now, led=int(self.led))
        expires = datetime.strptime(cmd["expires_at"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
        if now > expires:
            status = "expired"
        elif cmd["action"] in ("led_on", "led_off"):
            self.led = cmd["action"] == "led_on"   # спочатку застосування...
            status = "applied"
        else:
            status = "rejected"
        self.cache[cid] = status
        return ack_payload(cid, status, device=self.device, t=now, led=int(self.led))   # ...потім ACK


def make_env(**cfg_over):
    """Повертає (cfg, store, transport, clock, processor, db_path)."""
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    cfg = Config(db_path=path, api_key="test-key", **cfg_over)
    store = Store(path)
    transport = FakeTransport()
    clock = Clock()
    proc = Processor(cfg, store, transport, clock)
    return cfg, store, transport, clock, proc, path


def make_client(case, cfg: Config):
    """TestClient для API; з'єднання з БД закривається ДО видалення тимчасового файлу (cleanup — LIFO)."""
    from fastapi.testclient import TestClient

    from server.api import create_app

    app = create_app(cfg)
    case.addCleanup(app.state.store.close)
    return TestClient(app)


def cleanup(store: Store, path: str) -> None:
    store.close()
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(path + suffix)
        except FileNotFoundError:
            pass
