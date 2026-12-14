"""HTTP API та панель (FastAPI). Запуск:  uvicorn server.api:create_app --factory --port 8000

GET  /api/devices/{id}/latest       200 + остання подія | 200 + null | 404 (невідомий пристрій)
GET  /api/devices/{id}/events       до `limit` (1..100) подій у хронологічному порядку
GET  /api/devices/{id}/state        поточний стан: два давачі, пошта, LED/команда, онлайн, джерело даних
GET  /api/devices/{id}/latency      затримки за виконаними командами (кожна в межах одного годинника)
GET  /api/devices/{id}/commands     історія команд
GET  /api/devices/{id}/incidents    mail_event, left_open, short_open_ignored, gap_rebaseline
POST /api/devices/{id}/commands     створює команду led_on|led_off (потрібен X-API-Key)
GET  /api/health
"""
from __future__ import annotations

import hmac
from datetime import datetime, timezone
from pathlib import Path as FsPath
from typing import Annotated, Literal

from fastapi import FastAPI, Header, HTTPException, Path, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict

from .config import Config
from .contract import SENSORS, new_command
from .latency import latency_report
from .store import Store

DEVICE_ID_PATTERN = r"^[a-z0-9][a-z0-9-]{2,31}$"
WEB_DIR = FsPath(__file__).parent / "web"

DeviceId = Annotated[str, Path(pattern=DEVICE_ID_PATTERN)]
Limit = Annotated[int, Query(ge=1, le=100)]


class CommandIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["led_on", "led_off"]


def create_app(cfg: Config | None = None) -> FastAPI:
    cfg = cfg or Config.from_env()
    store = Store(cfg.db_path)
    app = FastAPI(title="Mailbox IoT API (variant 23)", version="1.0")
    app.state.store = store      # щоб тести могли закрити з'єднання (Windows не видаляє відкритий файл БД)

    def known(device_id: str) -> None:
        if device_id not in cfg.known_devices:
            raise HTTPException(status_code=404, detail="unknown device")

    @app.get("/api/health")
    def health() -> dict:
        return {"status": "ok", "events": store.count_events()}

    @app.get("/api/devices/{device_id}/latest")
    def latest(device_id: DeviceId):
        known(device_id)
        return store.latest_event(device_id)           # null, якщо подій ще немає

    @app.get("/api/devices/{device_id}/events")
    def events(device_id: DeviceId, limit: Limit = 30):
        known(device_id)
        return store.events(device_id, limit)

    @app.get("/api/devices/{device_id}/commands")
    def commands(device_id: DeviceId, limit: Limit = 30):
        known(device_id)
        return store.commands(device_id, limit)

    @app.get("/api/devices/{device_id}/incidents")
    def incidents(device_id: DeviceId, limit: Limit = 30):
        known(device_id)
        return store.incidents(device_id, limit)

    @app.get("/api/devices/{device_id}/state")
    def state(device_id: DeviceId):
        known(device_id)
        states = {name: store.get_state(device_id, name) for name in SENSORS}
        flags = store.flags(device_id)
        last_cmd = store.last_command(device_id)
        latest = store.latest_event(device_id)
        # Стан LED беремо з ACK (фактичний вивід); без підтвердження він "unknown".
        actuator = "unknown"
        if last_cmd and last_cmd["status"] == "applied":
            actuator = "on" if last_cmd["led_state"] == 1 else "off"
        elif last_cmd is None and latest:
            actuator = "off"
        return {
            "device_id": device_id,
            "sensors": {
                name: {
                    "door": st.door,
                    "opened_at": st.opened_at.isoformat().replace("+00:00", "Z") if st.opened_at else None,
                    "left_open": st.left_open_notified,
                    "cycles": st.mail_count,
                }
                for name, st in states.items()
            },
            "mail_count": states["slot"].mail_count,
            "mail_waiting": flags["mail_waiting"],
            "device_online": flags["online"],
            "led": actuator,
            "last_command": last_cmd,
            "latest_event": latest,
            "data_origin": (latest or {}).get("source"),
            "server_time": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }

    @app.get("/api/devices/{device_id}/latency")
    def latency(device_id: DeviceId, limit: Limit = 100):
        known(device_id)
        return latency_report(store, device_id, limit)

    @app.post("/api/devices/{device_id}/commands", status_code=202)
    def post_command(device_id: DeviceId, body: CommandIn, x_api_key: Annotated[str | None, Header()] = None):
        known(device_id)
        if not cfg.api_key:
            raise HTTPException(status_code=403, detail="write API disabled: set API_KEY")
        if x_api_key is None or not hmac.compare_digest(x_api_key.encode(), cfg.api_key.encode()):
            raise HTTPException(status_code=401, detail="invalid API key")
        cmd = new_command(body.action, datetime.now(timezone.utc), cfg.command_ttl_s)
        store.create_command(device_id, cmd, "api")      # далі його відправить outbox обробника
        return {**cmd, "status": "created"}

    @app.get("/api/devices/{device_id}/commands/{command_id}")
    def command_status(device_id: DeviceId, command_id: Annotated[str, Path(pattern=r"^[A-Za-z0-9_-]{1,40}$")]):
        known(device_id)
        row = store.get_command(command_id)
        if row is None or row["device_id"] != device_id:
            raise HTTPException(status_code=404, detail="unknown command")
        return row

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(WEB_DIR / "index.html")

    return app


# Запуск: uvicorn server.api:create_app --factory --port 8000   (конфіг — зі змінних середовища)
