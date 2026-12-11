"""Конфігурація серверної частини. Усі параметри — зі змінних середовища (без секретів у коді)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping


def _bool(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Config:
    # --- MQTT ---
    mqtt_host: str = "127.0.0.1"
    mqtt_port: int = 8883
    mqtt_user: str = ""
    mqtt_password: str = ""
    mqtt_tls: bool = True
    mqtt_client_id: str = "mailbox-processor"
    topic_prefix: str = "pzir/course"
    # --- сховище / API ---
    db_path: str = "mailbox.db"
    known_devices: tuple[str, ...] = ("mailbox-23",)
    api_key: str = ""
    # --- правило варіанта 23 (поштова скринька) ---
    min_open_ms: int = 1000      # мінімальна тривалість "відчинено", щоб цикл рахувався подією
    max_open_s: int = 60         # відчинено довше -> одноразове попередження left_open
    gap_limit_s: int = 120       # пауза між подіями більша -> стан невідомий, перебазування
    # --- політика свіжості подій ---
    late_after_s: int = 300      # старіше -> приймається, але позначається late
    reject_after_s: int = 3600   # старіше -> відхиляється (stale)
    future_skew_s: int = 60      # observed_at у майбутньому більше ніж на це -> відхиляється
    # --- команди ---
    command_ttl_s: int = 10
    ack_grace_s: int = 5

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Config":
        e = os.environ if env is None else env
        d = cls()

        def i(name: str, default: int) -> int:
            return int(e.get(name, default))

        devices = tuple(
            x.strip() for x in e.get("KNOWN_DEVICES", ",".join(d.known_devices)).split(",") if x.strip()
        )
        return cls(
            mqtt_host=e.get("MQTT_HOST", d.mqtt_host),
            mqtt_port=i("MQTT_PORT", d.mqtt_port),
            mqtt_user=e.get("MQTT_USER", d.mqtt_user),
            mqtt_password=e.get("MQTT_PASSWORD", d.mqtt_password),
            mqtt_tls=_bool(e.get("MQTT_TLS", "1" if d.mqtt_tls else "0")),
            mqtt_client_id=e.get("MQTT_CLIENT_ID", d.mqtt_client_id),
            topic_prefix=e.get("TOPIC_PREFIX", d.topic_prefix),
            db_path=e.get("DB_PATH", d.db_path),
            known_devices=devices,
            api_key=e.get("API_KEY", d.api_key),
            min_open_ms=i("MIN_OPEN_MS", d.min_open_ms),
            max_open_s=i("MAX_OPEN_S", d.max_open_s),
            gap_limit_s=i("GAP_LIMIT_S", d.gap_limit_s),
            late_after_s=i("LATE_AFTER_S", d.late_after_s),
            reject_after_s=i("REJECT_AFTER_S", d.reject_after_s),
            future_skew_s=i("FUTURE_SKEW_S", d.future_skew_s),
            command_ttl_s=i("COMMAND_TTL_S", d.command_ttl_s),
            ack_grace_s=i("ACK_GRACE_S", d.ack_grace_s),
        )
