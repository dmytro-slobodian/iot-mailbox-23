"""Затримки наскрізного циклу. Годинники пристрою й сервера між собою НЕ порівнюються.

  server_rtt_ms    сервер: відправка команди -> отримання ACK
  server_total_ms  сервер: отримання події -> отримання ACK
  device_loop_ms   пристрій (millis): спрацював давач -> світлодіод перемкнуто (повний цикл через хмару)
"""
from __future__ import annotations

from statistics import median

from .contract import parse_utc
from .store import Store

METRICS = ("server_rtt_ms", "server_total_ms", "device_loop_ms")


def _ms(start: str | None, end: str | None) -> int | None:
    if not start or not end:
        return None
    return round((parse_utc(end) - parse_utc(start)).total_seconds() * 1000)


def latency_report(store: Store, device_id: str, limit: int = 100) -> dict:
    rows = []
    for cmd in store.applied_commands(device_id, limit):
        ev = store.get_event(cmd["trigger_event_id"]) if cmd["trigger_event_id"] else None
        loop = None
        if ev and ev["boot"] == cmd["boot"]:          # millis() порівнянні лише в межах одного запуску
            loop = (cmd["executed_uptime_ms"] - ev["uptime_ms"]) & 0xFFFFFFFF
        rows.append({
            "command_id": cmd["command_id"],
            "origin": cmd["origin"],
            "server_rtt_ms": _ms(cmd["sent_at"], cmd["ack_received_at"]),
            "server_total_ms": _ms(ev["received_at"], cmd["ack_received_at"]) if ev else None,
            "device_loop_ms": loop,
        })
    summary = {}
    for name in METRICS:
        values = [r[name] for r in rows if r[name] is not None]
        summary[name] = ({"n": len(values), "min": min(values), "median": median(values), "max": max(values)}
                         if values else {"n": 0})
    return {"summary": summary, "commands": rows}
