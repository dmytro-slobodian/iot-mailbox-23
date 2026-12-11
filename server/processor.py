"""Обробник подій: MQTT -> валідація -> БД -> правило -> команда -> ACK.

Запуск:  python -m server.processor
Усю логіку (handle_*, tick) відокремлено від MQTT через інтерфейс Transport,
тому її можна перевіряти тестами без брокера.
"""
from __future__ import annotations

import json
import logging
import signal
import threading
import time
from datetime import datetime, timezone
from typing import Callable, Protocol

from .config import Config
from .contract import (
    ContractError, new_command, parse_topic, to_iso, topic_for, validate_ack, validate_event,
)
from .policy import PolicyConfig, advance, check_timeout, is_out_of_order
from .store import Store

log = logging.getLogger("processor")
UTC = timezone.utc


class Transport(Protocol):
    def publish(self, topic: str, payload: str, qos: int) -> bool: ...


class Result:
    """Результат обробки одного повідомлення (для тестів і журналу)."""

    def __init__(self, outcome: str, detail: str = "", actions: list | None = None):
        self.outcome = outcome          # accepted | duplicate | rejected | ack_ok | ack_<...> | status
        self.detail = detail
        self.actions = actions or []

    def __repr__(self) -> str:
        return f"Result({self.outcome!r}, {self.detail!r}, {[a.kind for a in self.actions]})"


class Processor:
    def __init__(self, cfg: Config, store: Store, transport: Transport,
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC)):
        self.cfg = cfg
        self.store = store
        self.transport = transport
        self.clock = clock
        self.policy = PolicyConfig(cfg.min_open_ms, cfg.max_open_s, cfg.gap_limit_s)

    # -------------------------------------------------------------- маршрутизація
    def on_message(self, topic: str, payload: bytes) -> Result:
        now = self.clock()
        try:
            device, kind = parse_topic(self.cfg.topic_prefix, topic)
        except ContractError as exc:
            return self._reject(now, None, topic, "?", exc)
        if device not in self.cfg.known_devices:
            return self._reject(now, device, topic, kind, ContractError("unknown_device", device))
        try:
            if kind == "telemetry":
                return self.handle_event(device, topic, payload, now)
            if kind == "ack":
                return self.handle_ack(device, topic, payload, now)
            if kind == "status":
                return self.handle_status(device, payload, now)
        except Exception:  # одне погане повідомлення не повинно зупиняти обробник
            log.exception("unhandled error topic=%s", topic)
            return Result("error")
        return Result("ignored", kind)  # command обробник не споживає

    def _reject(self, now: datetime, device: str | None, topic: str, kind: str, exc: ContractError) -> Result:
        self.store.add_rejection(now, device, topic, kind, exc.reason, exc.detail)
        log.warning("REJECT kind=%s topic=%s reason=%s detail=%s", kind, topic, exc.reason, exc.detail)
        return Result("rejected", exc.reason)

    # ------------------------------------------------------------------ телеметрія
    def handle_event(self, device: str, topic: str, payload: bytes, now: datetime) -> Result:
        try:
            ev = validate_event(device, payload, now, reject_after_s=self.cfg.reject_after_s,
                                future_skew_s=self.cfg.future_skew_s)
        except ContractError as exc:
            return self._reject(now, device, topic, "telemetry", exc)

        with self.store.tx():
            if self.store.event_exists(ev.event_id):          # ідемпотентність за event_id
                log.info("DUPLICATE event_id=%s", ev.event_id)
                return Result("duplicate", ev.event_id)

            state = self.store.get_state(device)
            if is_out_of_order(state, ev.observed_at):
                exc = ContractError("out_of_order", f"{to_iso(ev.observed_at)} <= {to_iso(state.last_observed_at)}")
                self.store.add_rejection(now, device, topic, "telemetry", exc.reason, exc.detail)
                log.warning("REJECT topic=%s reason=%s", topic, exc.reason)
                return Result("rejected", exc.reason)

            late = (now - ev.observed_at).total_seconds() > self.cfg.late_after_s
            self.store.insert_event(ev, now, late)
            new_state, actions = advance(state, ev.value, ev.observed_at, self.policy)
            self.store.save_state(device, new_state, now)
            for a in actions:
                if a.kind != "opened":      # "opened" — звичайний перехід, не інцидент
                    self.store.add_incident(device, a.kind, ev.observed_at, ev.event_id, a.detail)
                if a.kind == "mail_event":
                    cmd = new_command("led_on", now, self.cfg.command_ttl_s)
                    self.store.insert_command(device, cmd, "auto:mail_event", ev.event_id)
                    self.store.set_mail_waiting(device, True, now)
                    log.info("MAIL_EVENT device=%s event_id=%s duration_ms=%s -> command_id=%s",
                             device, ev.event_id, a.detail["duration_ms"], cmd["command_id"])
        log.info("EVENT event_id=%s device=%s value=%s late=%s actions=%s",
                 ev.event_id, device, ev.value, late, [a.kind for a in actions])
        return Result("accepted", ev.event_id, actions)

    # ------------------------------------------------------------------------- ACK
    def handle_ack(self, device: str, topic: str, payload: bytes, now: datetime) -> Result:
        try:
            ack = validate_ack(device, payload)
        except ContractError as exc:
            return self._reject(now, device, topic, "ack", exc)
        outcome = self.store.apply_ack(ack.command_id, ack.device_id, ack.status, ack.ack_at, now)
        if outcome != "ok":
            log.warning("ACK %s command_id=%s", outcome, ack.command_id)
            if outcome != "duplicate_ack":
                self.store.add_rejection(now, device, topic, "ack", outcome, ack.command_id)
            return Result("ack_" + outcome, ack.command_id)
        log.info("ACK command_id=%s status=%s", ack.command_id, ack.status)
        return Result("ack_ok", ack.command_id)

    # ---------------------------------------------------------------------- статус
    def handle_status(self, device: str, payload: bytes, now: datetime) -> Result:
        text = payload.decode("utf-8", "replace").strip()
        if text not in ("online", "offline"):
            return self._reject(now, device, topic_for(self.cfg.topic_prefix, device, "status"), "status",
                                ContractError("bad_status_payload", text[:20]))
        with self.store.tx():
            prev = self.store.set_online(device, text == "online", now)
            # Пристрій повернувся (після перезапуску LED вимкнений), а «пошту забрано» ще не підтверджено:
            # повторюємо останній намір. Якщо користувач уже натиснув «забрано», але ACK ще не дійшов,
            # led_on знову засвітив би LED, тому в цьому разі повторюємо led_off.
            if text == "online" and prev is not True and self.store.flags(device)["mail_waiting"]:
                last = self.store.last_intent(device)
                taken = (last is not None and last["action"] == "led_off"
                         and last["status"] in ("created", "sent", "unknown"))
                cmd = new_command("led_off" if taken else "led_on", now, self.cfg.command_ttl_s)
                self.store.insert_command(device, cmd, "auto:resync", None)
                log.info("RESYNC device=%s command_id=%s action=%s", device, cmd["command_id"], cmd["action"])
        log.info("STATUS device=%s %s", device, text)
        return Result("status", text)

    # ------------------------------------------------------------------------ тік
    def tick(self, now: datetime | None = None) -> None:
        """Часові умови, відправка команд (outbox) і тайм-аут ACK."""
        now = now or self.clock()

        # 1) відчинено задовго (часова умова без нових подій). opened_at записано годинником пристрою,
        #    тому час сервера переводимо в годинник пристрою за зсувом останньої події: інакше відставання
        #    годинника (напр. сповільнена симуляція) давало б хибне попередження одразу після відчинення.
        for device in self.store.device_ids():
            with self.store.tx():
                state = self.store.get_state(device)
                device_now = now - self.store.clock_offset(device)
                new_state, actions = check_timeout(state, device_now, self.policy)
                if actions:
                    self.store.save_state(device, new_state, now)
                    for a in actions:
                        self.store.add_incident(device, a.kind, now, None, a.detail)
                        log.warning("LEFT_OPEN device=%s %s", device, a.detail)

        # 2) команди, що не встигли піти до закінчення терміну, більше не надсилаємо
        self.store.expire_unsent(now)

        # 3) outbox: created -> publish (QoS 1) -> sent
        for cmd in self.store.created_commands():
            payload = json.dumps(
                {k: cmd[k] for k in ("command_id", "action", "issued_at", "expires_at")}, separators=(",", ":")
            )
            topic = topic_for(self.cfg.topic_prefix, cmd["device_id"], "command")
            if self.transport.publish(topic, payload, 1):
                self.store.mark_sent(cmd["command_id"], now)
                log.info("COMMAND_SENT command_id=%s action=%s origin=%s", cmd["command_id"], cmd["action"], cmd["origin"])
            else:
                log.warning("COMMAND_PENDING command_id=%s (брокер недоступний, повторимо)", cmd["command_id"])
                break  # зберігаємо порядок команд

        # 4) немає ACK до дедлайну -> unknown (а не "вимкнено")
        n = self.store.mark_unknown(now, self.cfg.ack_grace_s)
        if n:
            log.warning("ACK_TIMEOUT %d command(s) -> unknown", n)


# ===================================================================== MQTT-обгортка
class MqttTransport:
    def __init__(self, client):
        self.client = client

    def publish(self, topic: str, payload: str, qos: int) -> bool:
        if not self.client.is_connected():
            return False
        try:
            info = self.client.publish(topic, payload, qos=qos)
            info.wait_for_publish(timeout=5)       # PUBACK від брокера
            return bool(info.is_published())
        except (RuntimeError, ValueError):
            return False


def connect(cfg: Config):
    """Створює MQTT-клієнт і Processor, запускає мережевий потік. Повертає (client, proc, store)."""
    import paho.mqtt.client as mqtt

    store = Store(cfg.db_path)
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=cfg.mqtt_client_id,
                         protocol=mqtt.MQTTv311, clean_session=False)     # черга QoS 1 під час простою
    if cfg.mqtt_user:
        client.username_pw_set(cfg.mqtt_user, cfg.mqtt_password)
    if cfg.mqtt_tls:
        client.tls_set()                                                   # перевірка сертифіката за системними CA
    client.reconnect_delay_set(min_delay=1, max_delay=30)

    proc = Processor(cfg, store, MqttTransport(client))

    def on_connect(c, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            log.error("MQTT connect failed: %s", reason_code)
            return
        log.info("MQTT connected to %s:%s", cfg.mqtt_host, cfg.mqtt_port)
        for kind in ("telemetry", "ack", "status"):
            c.subscribe(f"{cfg.topic_prefix}/+/{kind}", qos=1)

    def on_disconnect(c, userdata, flags, reason_code, properties):
        log.warning("MQTT disconnected: %s (авто-перепідключення)", reason_code)

    def on_message(c, userdata, msg):
        res = proc.on_message(msg.topic, msg.payload)
        log.debug("%s -> %r", msg.topic, res)

    client.on_connect, client.on_disconnect, client.on_message = on_connect, on_disconnect, on_message
    client.connect_async(cfg.mqtt_host, cfg.mqtt_port, keepalive=30)
    client.loop_start()
    return client, proc, store


def run(cfg: Config) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    client, proc, store = connect(cfg)
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    while not stop.wait(1.0):
        try:
            proc.tick()
        except Exception:
            log.exception("tick failed")
    client.loop_stop()
    client.disconnect()
    store.close()


if __name__ == "__main__":
    run(Config.from_env())
