"""Інтеграційна перевірка з РЕАЛЬНИМ MQTT-брокером (amqtt, локально) — не входить у `unittest discover`.

Запуск:  pip install amqtt && python -m tests.integration_mqtt

Перевіряє справжній мережевий шлях обробника (paho, QoS 1, перепідключення, outbox):
  S1  повний цикл: телеметрія -> правило -> команда -> ACK -> applied;
  S2  брокер недоступний під час створення команди -> після старту брокера команда йде рівно один раз.
Пристрій тут емулює Python-двійник (FakeAgent) — це перевірка СЕРВЕРА, а не доказ маршруту А.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone

import paho.mqtt.client as mqtt
from amqtt.broker import Broker

from server.config import Config
from server.processor import connect
from tests.helpers import DEV, FakeAgent, event_payload

PORT = 18830
UTC = timezone.utc
BROKER_CFG = {
    "listeners": {"default": {"type": "tcp", "bind": f"127.0.0.1:{PORT}"}},
    "plugins": {"amqtt.plugins.authentication.AnonymousAuthPlugin": {"allow_anonymous": True}},
}


class BrokerThread:
    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.broker: Broker | None = None
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()

    def start(self):
        async def _s():
            self.broker = Broker(BROKER_CFG)
            await self.broker.start()
        asyncio.run_coroutine_threadsafe(_s(), self.loop).result(15)

    def stop(self):
        async def _x():
            await self.broker.shutdown()
        asyncio.run_coroutine_threadsafe(_x(), self.loop).result(15)


def wait_for(cond, timeout=15.0, step=0.1):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(step)
    return False


class Device:
    """Двійник пристрою: публікує телеметрію, виконує команди через FakeAgent, шле ACK."""

    def __init__(self):
        self.agent = FakeAgent()
        self.commands: list[dict] = []
        self.c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="device-double", protocol=mqtt.MQTTv311,
                             clean_session=False)
        self.c.on_connect = lambda c, u, f, rc, p: c.subscribe(f"pzir/course/{DEV}/command", qos=1)
        self.c.on_message = self._on_msg

    def _on_msg(self, c, u, msg):
        body = json.loads(msg.payload)
        self.commands.append(body)
        ack = self.agent.on_command(msg.payload.decode(), datetime.now(UTC))
        c.publish(f"pzir/course/{DEV}/ack", ack, qos=1)

    def start(self):
        self.c.connect("127.0.0.1", PORT, 30)
        self.c.loop_start()
        wait_for(self.c.is_connected, 5)

    def send_event(self, value: int, seq: int, event_id: str | None = None):
        p = event_payload(datetime.now(UTC), value, seq, event_id=event_id)
        self.c.publish(f"pzir/course/{DEV}/telemetry", p, qos=1).wait_for_publish(5)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    failures = 0
    fd, db = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    cfg = Config(mqtt_host="127.0.0.1", mqtt_port=PORT, mqtt_tls=False, db_path=db, api_key="k",
                 mqtt_client_id="processor-itest", command_ttl_s=20)

    # ---- S2 спочатку: брокера ще немає, обробник уже працює
    client, proc, store = connect(cfg)
    stop = threading.Event()

    def ticker():
        while not stop.wait(0.3):
            proc.tick()
    threading.Thread(target=ticker, daemon=True).start()

    now = datetime.now(UTC)
    for n, (off, val) in enumerate(((-6, 0), (-3, 1), (0, 0)), 1):   # цикл відбувся, поки брокера немає
        t = now.replace(microsecond=0)
        from datetime import timedelta
        proc.on_message(f"pzir/course/{DEV}/telemetry", event_payload(t + timedelta(seconds=off), val, n))
    time.sleep(1.0)
    pending = [c for c in store.commands(DEV, 10) if c["status"] == "created"]
    ok = len(pending) == 1
    print(f"[S2] команда створена, брокера немає -> created: {'OK' if ok else 'FAIL'}")
    failures += not ok

    brk = BrokerThread()
    brk.start()
    dev = Device()
    dev.start()
    ok = wait_for(lambda: len(dev.commands) >= 1 and store.commands(DEV, 10)[0]["status"] == "applied", 20)
    time.sleep(2.0)                                     # переконуємось, що дубля немає
    ok = ok and len(dev.commands) == 1 and dev.agent.led is True
    print(f"[S2] брокер піднявся -> команда рівно 1 раз, applied, LED=on: {'OK' if ok else 'FAIL'} "
          f"(отримано команд: {len(dev.commands)})")
    failures += not ok

    # ---- S1: повний цикл через мережу
    dev.commands.clear()
    base_seq = 4                                        # після трьох подій S2
    dev.send_event(1, base_seq)
    time.sleep(1.2)
    dev.send_event(0, base_seq + 1)
    dup_id = str(uuid.uuid4())
    ok = wait_for(lambda: len(dev.commands) == 1, 15)
    cmd_id = dev.commands[0]["command_id"] if dev.commands else None
    ok = ok and wait_for(lambda: store.get_command(cmd_id)["status"] == "applied", 10)
    print(f"[S1] подія -> команда -> ACK -> applied: {'OK' if ok else 'FAIL'} (command_id={cmd_id})")
    failures += not ok

    # дубль event_id по мережі (QoS 1 повтор)
    n_before = store.count_events(DEV)
    dev.send_event(1, base_seq + 2, event_id=dup_id)
    dev.send_event(1, base_seq + 2, event_id=dup_id)
    time.sleep(1.0)
    ok = store.count_events(DEV) == n_before + 1
    print(f"[S1] дубль event_id по MQTT -> один запис: {'OK' if ok else 'FAIL'}")
    failures += not ok

    stop.set()
    client.loop_stop()
    client.disconnect()
    dev.c.loop_stop()
    brk.stop()
    store.close()
    for s in ("", "-wal", "-shm"):
        try:
            os.remove(db + s)
        except FileNotFoundError:
            pass
    print("ПІДСУМОК:", "УСПІХ" if failures == 0 else f"ПОМИЛОК: {failures}")
    return failures


if __name__ == "__main__":
    raise SystemExit(main())
