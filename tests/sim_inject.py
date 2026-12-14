"""Повідомлення з ПК для перевірки захисту: повтори, порушення порядку й контракту.

    python -m tests.sim_inject --db шлях.db telemetry   # повтор, старий номер, хибні дані
    python -m tests.sim_inject --db шлях.db command     # повтор уже виконаної команди

Це не дані пристрою: усе, крім повтору, навмисно некоректне.
"""
from __future__ import annotations

import argparse
import json
import time
import uuid
from datetime import datetime, timedelta, timezone

import paho.mqtt.client as mqtt

from server.contract import to_iso
from server.store import Store

DEV = "mailbox-23"
PREFIX = f"pzir/course/{DEV}"
FIELDS = ("event_id", "device_id", "sensor", "observed_at", "metric", "value", "unit", "source", "boot", "seq",
          "uptime_ms")


def telemetry_cases(store: Store) -> list[tuple[str, dict]]:
    events = store.events(DEV, 100)
    last = {"schema_version": 2, **{k: events[-1][k] for k in FIELDS}}
    now = datetime.now(timezone.utc)
    fresh = {**last, "observed_at": to_iso(now)}
    return [
        ("повтор того самого event_id", last),
        ("старий номер seq", {**fresh, "event_id": str(uuid.uuid4()), "seq": 1}),
        ("значення поза діапазоном", {**fresh, "event_id": str(uuid.uuid4()), "value": 5}),
        ("зайве поле", {**fresh, "event_id": str(uuid.uuid4()), "extra": 1}),
        ("подія двогодинної давності",
         {**fresh, "event_id": str(uuid.uuid4()), "observed_at": to_iso(now - timedelta(hours=2))}),
    ]


def command_cases(store: Store) -> list[tuple[str, dict]]:
    done = store.applied_commands(DEV, 100)[-1]
    return [("повтор виконаної команди " + done["command_id"],
             {k: done[k] for k in ("command_id", "action", "issued_at", "expires_at")})]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", required=True)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=1883)
    ap.add_argument("kind", choices=("telemetry", "command"))
    args = ap.parse_args()

    store = Store(args.db)
    cases = telemetry_cases(store) if args.kind == "telemetry" else command_cases(store)
    store.close()

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="mailbox-inject")
    client.connect(args.host, args.port)
    client.loop_start()
    for label, body in cases:
        client.publish(f"{PREFIX}/{args.kind}", json.dumps(body, separators=(",", ":")), qos=1).wait_for_publish(5)
        print("надіслано:", label)
        time.sleep(0.5)
    client.loop_stop()
    client.disconnect()


if __name__ == "__main__":
    main()
