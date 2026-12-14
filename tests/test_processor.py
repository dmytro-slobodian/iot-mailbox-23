"""Інтеграційні тести обробника: БД + правило + команди + ACK (без брокера, через Transport-двійник).

Нумерація T1..T10 відповідає матриці тестів у методичці (розділ 7), адаптованій до варіанта 23.
"""
import json
import unittest
import uuid
from datetime import timedelta

from server.contract import to_iso
from server.processor import Processor
from tests.helpers import (
    DEV, T0, TOPIC_A, TOPIC_S, TOPIC_T, FakeAgent, FakeTransport, ack_payload, cleanup, event_payload, make_client,
    make_env,
)


class ProcessorBase(unittest.TestCase):
    def setUp(self):
        self.cfg, self.store, self.tr, self.clock, self.proc, self.path = make_env()
        self.addCleanup(cleanup, self.store, self.path)
        self.seq = 0

    def feed(self, at_s: float, value: int, **kw):
        """Подія, що спостерігалась у T0+at_s і надійшла миттєво."""
        t = T0 + timedelta(seconds=at_s)
        self.clock.now = t
        self.seq += 1
        return self.proc.on_message(TOPIC_T, event_payload(t, value, self.seq, **kw))

    def mail_cycle(self, start_s: float, open_for_s: float = 3.0):
        self.feed(start_s, 1)
        return self.feed(start_s + open_for_s, 0)

    def commands(self, status=None):
        rows = self.store.commands(DEV, 100)
        return [r for r in rows if status is None or r["status"] == status]


class MailCycleTests(ProcessorBase):
    def test_T1_cycle_gives_one_led_on_command_after_close(self):
        self.feed(0, 0)
        self.feed(10, 1)
        self.assertEqual(self.commands(), [])                           # відчинено — команди ще немає
        res = self.feed(13, 0)
        self.assertEqual([a.kind for a in res.actions], ["mail_event"])
        cmds = self.commands()
        self.assertEqual([(c["action"], c["status"], c["origin"]) for c in cmds], [("led_on", "created", "auto:mail_event")])
        self.proc.tick()
        self.assertEqual(self.commands()[0]["status"], "sent")
        topic, body, qos = self.tr.sent[0]
        self.assertEqual((topic, body["action"], qos), (f"pzir/course/{DEV}/command", "led_on", 1))

    def test_T2_no_command_for_short_open_or_heartbeats(self):
        self.feed(0, 0)
        for s in (30, 60, 90):
            self.feed(s, 0)                                               # heartbeat
        self.feed(100, 1)
        res = self.feed(100.5, 0)                                         # 500 мс < межі 1000 мс
        self.assertEqual([a.kind for a in res.actions], ["short_open_ignored"])
        self.assertEqual(self.commands(), [])
        self.assertEqual(self.store.get_state(DEV, "slot").mail_count, 0)

    def test_T3_full_loop_with_agent_ack_then_led_off(self):
        agent = FakeAgent()
        self.feed(0, 0)
        self.mail_cycle(10)
        self.proc.tick()
        topic, body, _ = self.tr.sent[-1]
        ack = agent.on_command(json.dumps(body), self.clock.now)
        self.assertTrue(agent.led)
        self.assertEqual(self.proc.on_message(TOPIC_A, ack).outcome, "ack_ok")
        self.assertEqual(self.commands()[0]["status"], "applied")
        self.assertTrue(self.store.flags(DEV)["mail_waiting"])           # пошту ще не забрано

        from server.contract import new_command
        off = new_command("led_off", self.clock.now, 10)
        self.store.create_command(DEV, off, "api")
        self.proc.tick()
        ack2 = agent.on_command(json.dumps(self.tr.sent[-1][1]), self.clock.now)
        self.proc.on_message(TOPIC_A, ack2)
        self.assertFalse(agent.led)
        self.assertFalse(self.store.flags(DEV)["mail_waiting"])
        self.assertEqual(self.store.get_command(off["command_id"])["status"], "applied")

    def test_T4_duplicate_event_id_changes_nothing(self):
        self.feed(0, 0)
        self.feed(10, 1)
        eid = str(uuid.uuid4())
        t = T0 + timedelta(seconds=13)
        self.clock.now = t
        payload = event_payload(t, 0, 3, event_id=eid)
        first = self.proc.on_message(TOPIC_T, payload)
        again = self.proc.on_message(TOPIC_T, payload)                    # повторна доставка QoS 1
        self.assertEqual((first.outcome, again.outcome), ("accepted", "duplicate"))
        self.assertEqual(self.store.count_events(DEV), 3)
        self.assertEqual(len(self.commands()), 1)
        self.assertEqual(self.store.get_state(DEV, "slot").mail_count, 1)

    def test_T5_invalid_payload_is_rejected_and_state_unchanged(self):
        self.feed(0, 0)
        before = self.store.get_state(DEV, "slot")
        self.clock.now = T0 + timedelta(seconds=1)
        res = self.proc.on_message(TOPIC_T, event_payload(self.clock.now, value="open"))
        self.assertEqual((res.outcome, res.detail), ("rejected", "bad_value"))
        self.assertEqual(self.store.get_state(DEV, "slot"), before)
        self.assertEqual(self.store.count_events(DEV), 1)
        self.assertEqual(self.store.rejections()[0]["reason"], "bad_value")

    def test_T6_topic_device_mismatch_is_rejected_with_reason(self):
        self.clock.now = T0
        res = self.proc.on_message(TOPIC_T, event_payload(T0, 1, device="mailbox-99"))
        self.assertEqual((res.outcome, res.detail), ("rejected", "device_mismatch"))
        rej = self.store.rejections()[0]
        self.assertEqual((rej["reason"], rej["device_id"]), ("device_mismatch", DEV))
        self.assertEqual(self.store.count_events(), 0)

    def test_unknown_device_and_bad_topic_rejected(self):
        res = self.proc.on_message("pzir/course/mailbox-77/telemetry", event_payload(T0, 1, device="mailbox-77"))
        self.assertEqual(res.detail, "unknown_device")
        res = self.proc.on_message("some/other/topic", b"{}")
        self.assertEqual(res.detail, "bad_topic")


class CommandLifecycleTests(ProcessorBase):
    def _one_command(self):
        self.feed(0, 0)
        self.mail_cycle(10)
        self.proc.tick()
        return self.tr.sent[-1][1]

    def test_T7_no_ack_before_deadline_gives_unknown_not_applied(self):
        body = self._one_command()
        self.clock.advance(10 + 4)                                         # TTL 10 с + 4 с < grace 5 с
        self.proc.tick()
        self.assertEqual(self.store.get_command(body["command_id"])["status"], "sent")
        self.clock.advance(2)                                              # вийшли за expires_at + grace
        self.proc.tick()
        self.assertEqual(self.store.get_command(body["command_id"])["status"], "unknown")
        # інтерфейс не вважає LED увімкненим без підтвердження
        api = make_client(self, self.cfg)
        st = api.get(f"/api/devices/{DEV}/state").json()
        self.assertEqual(st["led"], "unknown")
        self.assertEqual(st["last_command"]["status"], "unknown")

    def test_late_ack_resolves_unknown_to_applied(self):
        body = self._one_command()
        self.clock.advance(30)
        self.proc.tick()
        self.assertEqual(self.store.get_command(body["command_id"])["status"], "unknown")
        self.assertEqual(self.proc.on_message(TOPIC_A, ack_payload(body["command_id"], t=self.clock.now, led=1)).outcome, "ack_ok")
        self.assertEqual(self.store.get_command(body["command_id"])["status"], "applied")

    def test_duplicate_ack_is_idempotent_and_unknown_command_rejected(self):
        body = self._one_command()
        a = ack_payload(body["command_id"], t=self.clock.now, led=1)
        self.assertEqual(self.proc.on_message(TOPIC_A, a).outcome, "ack_ok")
        self.assertEqual(self.proc.on_message(TOPIC_A, a).outcome, "ack_duplicate_ack")
        self.assertEqual(self.proc.on_message(TOPIC_A, ack_payload("cmd-doesnotexist")).outcome, "ack_unknown_command")

    def test_agent_does_not_apply_expired_command_and_server_marks_expired(self):
        body = self._one_command()
        agent = FakeAgent()
        late = self.clock.now + timedelta(seconds=11)                      # прострочена команда
        ack = agent.on_command(json.dumps(body), late)
        self.assertFalse(agent.led)                                        # T-прострочена: LED не змінено
        self.proc.on_message(TOPIC_A, ack)
        self.assertEqual(self.store.get_command(body["command_id"])["status"], "expired")

    def test_agent_ignores_repeated_command_id_and_returns_previous_result(self):
        body = self._one_command()
        agent = FakeAgent()
        first = agent.on_command(json.dumps(body), self.clock.now)
        agent.led = False                                                  # імітуємо зміну між повторами
        second = agent.on_command(json.dumps(body), self.clock.now)
        self.assertFalse(agent.led)                                        # повторно НЕ застосовано
        self.assertEqual(json.loads(first)["status"], json.loads(second)["status"])

    def test_ack_from_other_device_rejected(self):
        body = self._one_command()
        from server.config import Config
        cfg2 = Config(db_path=self.path, known_devices=(DEV, "mailbox-98"))
        proc2 = Processor(cfg2, self.store, self.tr, self.clock)
        res = proc2.on_message("pzir/course/mailbox-98/ack", ack_payload(body["command_id"], device="mailbox-98"))
        self.assertEqual(res.outcome, "ack_device_mismatch")
        self.assertEqual(self.store.get_command(body["command_id"])["status"], "sent")


class TwoSensorTests(ProcessorBase):
    def setUp(self):
        super().setUp()
        self.agent = FakeAgent()

    def cycle(self, start_s: float, sensor: str):
        self.feed(start_s, 1, sensor=sensor)
        return self.feed(start_s + 3, 0, sensor=sensor)

    def deliver(self):
        """Відправляє команди пристрою-двійнику й повертає його ACK обробнику."""
        n = len(self.tr.sent)
        self.proc.tick()
        for _, body, _ in self.tr.sent[n:]:
            self.proc.on_message(TOPIC_A, self.agent.on_command(json.dumps(body), self.clock.now))

    def kinds(self):
        return [i["kind"] for i in reversed(self.store.incidents(DEV, 50))]

    def test_slot_reports_mail_and_door_reports_pickup(self):
        self.cycle(10, "slot")
        self.deliver()
        self.assertTrue(self.agent.led)
        res = self.cycle(30, "door")
        self.assertEqual([a.kind for a in res.actions], ["mail_taken"])
        self.assertFalse(self.store.flags(DEV)["mail_waiting"])
        self.deliver()
        self.assertFalse(self.agent.led)
        self.assertEqual([(c["action"], c["origin"]) for c in reversed(self.commands())],
                         [("led_on", "auto:mail_event"), ("led_off", "auto:mail_taken")])
        self.assertEqual(self.store.get_state(DEV, "slot").mail_count, 1)
        self.assertEqual(self.store.get_state(DEV, "door").mail_count, 1)

    def test_door_cycle_without_mail_creates_no_command(self):
        res = self.cycle(10, "door")
        self.assertEqual([a.kind for a in res.actions], ["mail_taken"])
        self.assertEqual(self.commands(), [])

    def test_sensors_keep_independent_state(self):
        self.feed(10, 1, sensor="slot")
        res = self.feed(12, 0, sensor="door")                       # інший давач не завершує цикл щілини
        self.assertEqual([a.kind for a in res.actions], ["baseline"])
        res = self.feed(14, 0, sensor="slot")
        self.assertEqual([a.kind for a in res.actions], ["mail_event"])

    def test_lost_message_inside_cycle_does_not_invent_mail(self):
        self.feed(0, 0)
        self.feed(10, 1)
        self.seq += 1                                                # одне повідомлення загублено
        res = self.feed(14, 0)
        self.assertEqual([a.kind for a in res.actions], ["seq_gap", "baseline"])
        self.assertEqual(res.actions[0].detail["lost"], 1)
        self.assertEqual(self.commands(), [])
        self.assertEqual(self.store.get_state(DEV, "slot").door, "closed")

    def test_lost_message_also_forgets_the_other_sensor(self):
        self.feed(10, 1, sensor="door")
        self.seq += 1
        self.feed(14, 0, sensor="slot")
        self.assertEqual(self.store.get_state(DEV, "door").door, "unknown")

    def test_device_restart_rebaselines_instead_of_gap(self):
        self.feed(0, 0)
        self.feed(10, 1)
        self.seq = 0                                                 # новий запуск: seq знову з 1
        res = self.feed(20, 0, boot=2)
        self.assertEqual([a.kind for a in res.actions], ["device_restart", "baseline"])
        self.assertEqual(self.commands(), [])

    def test_repeated_seq_with_new_event_id_is_rejected(self):
        self.feed(0, 0)
        self.clock.now = T0 + timedelta(seconds=5)
        res = self.proc.on_message(TOPIC_T, event_payload(self.clock.now, 1, 1))
        self.assertEqual((res.outcome, res.detail), ("rejected", "out_of_order"))

    def test_resync_turns_led_off_if_pickup_command_was_lost(self):
        self.proc.on_message(TOPIC_S, b"online")
        self.cycle(10, "slot")
        self.deliver()
        self.proc.on_message(TOPIC_S, b"offline")
        self.tr.up = False
        self.cycle(30, "door")
        self.clock.advance(20)                                       # led_off прострочилась, не відправившись
        self.proc.tick()
        self.proc.on_message(TOPIC_S, b"online")
        self.assertEqual((self.commands()[0]["action"], self.commands()[0]["origin"]), ("led_off", "auto:resync"))

    def test_ack_with_wrong_led_state_is_reported(self):
        self.cycle(10, "slot")
        self.proc.tick()
        cid = self.tr.sent[-1][1]["command_id"]
        res = self.proc.on_message(TOPIC_A, ack_payload(cid, t=self.clock.now, led=0))
        self.assertEqual(res.outcome, "ack_actuator_mismatch")
        self.assertIn("actuator_mismatch", self.kinds())
        api = make_client(self, self.cfg)
        self.assertEqual(api.get(f"/api/devices/{DEV}/state").json()["led"], "off")

    def test_latency_uses_one_clock_per_segment(self):
        self.feed(0, 0)
        self.mail_cycle(10)                                          # зачинено на T0+13
        self.proc.tick()
        cid = self.tr.sent[-1][1]["command_id"]
        self.clock.now = T0 + timedelta(seconds=14)                  # сервер отримує ACK через 1 с
        executed = T0 + timedelta(seconds=13, milliseconds=800)      # пристрій виконав через 800 мс
        self.proc.on_message(TOPIC_A, ack_payload(cid, t=executed, led=1))
        api = make_client(self, self.cfg)
        row = api.get(f"/api/devices/{DEV}/latency").json()["commands"][0]
        self.assertEqual((row["server_rtt_ms"], row["server_total_ms"], row["device_loop_ms"]), (1000, 1000, 800))


class ResilienceTests(ProcessorBase):
    def test_T8_broker_down_keeps_command_created_then_sends_exactly_once(self):
        self.feed(0, 0)
        self.mail_cycle(10)
        self.tr.up = False
        self.proc.tick()
        self.proc.tick()
        self.assertEqual(self.commands()[0]["status"], "created")         # не втрачено й не позначено sent
        self.assertEqual(self.tr.sent, [])
        self.tr.up = True                                                  # брокер повернувся
        self.clock.advance(3)
        self.proc.tick()
        self.proc.tick()
        self.assertEqual(len(self.tr.sent), 1)                             # рівно одна відправка, без дубля
        self.assertEqual(self.commands()[0]["status"], "sent")

    def test_command_that_never_got_out_expires_instead_of_firing_late(self):
        self.feed(0, 0)
        self.mail_cycle(10)
        self.tr.up = False
        self.clock.advance(20)                                             # довше за TTL
        self.tr.up = True
        self.proc.tick()
        self.assertEqual(self.tr.sent, [])                                 # застарілу команду не надсилаємо
        self.assertEqual(self.commands()[0]["status"], "expired")

    def test_T9_late_event_is_flagged_and_very_old_event_rejected(self):
        self.clock.now = T0 + timedelta(seconds=600)
        t_late = T0                                                        # 10 хв тому: приймаємо з позначкою late
        res = self.proc.on_message(TOPIC_T, event_payload(t_late, 0, 1))
        self.assertEqual(res.outcome, "accepted")
        self.assertTrue(self.store.latest_event(DEV)["late"])
        self.clock.now = T0 + timedelta(hours=3)
        res = self.proc.on_message(TOPIC_T, event_payload(T0 + timedelta(seconds=5), 1, 2))   # > 1 год
        self.assertEqual((res.outcome, res.detail), ("rejected", "stale"))

    def test_out_of_order_event_rejected(self):
        self.feed(0, 0)
        self.feed(10, 1)
        self.clock.now = T0 + timedelta(seconds=11)
        res = self.proc.on_message(TOPIC_T, event_payload(T0 + timedelta(seconds=5), 0, 3))
        self.assertEqual((res.outcome, res.detail), ("rejected", "out_of_order"))
        self.assertEqual(self.store.get_state(DEV, "slot").door, "open")

    def test_T10_restart_restores_state_and_finishes_cycle(self):
        self.feed(0, 0)
        self.feed(10, 1)                                                   # відчинено...
        self.store.close()                                                 # ...перезапуск обробника
        from server.store import Store
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.proc = Processor(self.cfg, self.store, self.tr, self.clock)
        res = self.feed(14, 0)                                             # ...зачинено вже після рестарту
        self.assertEqual([a.kind for a in res.actions], ["mail_event"])
        self.assertEqual(self.store.get_state(DEV, "slot").mail_count, 1)
        self.assertEqual(self.store.count_events(DEV), 3)

    def test_left_open_timer_raises_incident_once_without_new_events(self):
        self.feed(0, 0)
        self.feed(10, 1)
        self.clock.now = T0 + timedelta(seconds=75)
        self.proc.tick()
        self.proc.tick()
        kinds = [i["kind"] for i in self.store.incidents(DEV, 20)]
        self.assertEqual(kinds.count("left_open"), 1)
        self.assertEqual(self.commands(), [])                              # попередження не створює команду

    def test_left_open_timer_uses_device_clock_when_device_lags(self):
        lag = timedelta(seconds=130)                                        # годинник пристрою відстає

        def feed_lagging(at_s, value):
            observed = T0 + timedelta(seconds=at_s)
            self.clock.now = observed + lag
            self.seq += 1
            return self.proc.on_message(TOPIC_T, event_payload(observed, value, self.seq))

        def left_open():
            return [i for i in self.store.incidents(DEV, 20) if i["kind"] == "left_open"]

        feed_lagging(0, 0)
        feed_lagging(10, 1)                                                 # щойно відчинено
        self.proc.tick()
        self.assertEqual(left_open(), [])                # не «задовго» одразу
        self.clock.now = T0 + timedelta(seconds=10 + 50) + lag
        self.proc.tick()
        self.assertEqual(left_open(), [])                # 50 с < 60 с
        self.clock.now = T0 + timedelta(seconds=10 + 65) + lag
        self.proc.tick()
        self.assertEqual(len(left_open()), 1)
        self.assertAlmostEqual(left_open()[0]["detail"]["open_for_s"], 65, delta=0.01)

    def test_resync_led_after_device_restart_when_mail_is_still_waiting(self):
        self.feed(0, 0)
        self.mail_cycle(10)
        self.proc.tick()
        self.proc.on_message(TOPIC_S, b"online")                           # перший статус: prev=None -> resync
        n_before = len(self.commands())
        self.proc.on_message(TOPIC_S, b"offline")
        self.proc.on_message(TOPIC_S, b"online")                           # пристрій перезапустився
        self.assertEqual(len(self.commands()), n_before + 1)
        self.assertEqual(self.commands()[0]["origin"], "auto:resync")
        self.assertEqual(self.proc.on_message(TOPIC_S, b"maybe").outcome, "rejected")

    def _user_takes_mail(self, at_s: float) -> str:
        """Користувач натискає «пошту забрано» в момент T0+at_s; повертає command_id команди led_off."""
        from server.contract import new_command
        self.clock.now = T0 + timedelta(seconds=at_s)
        off = new_command("led_off", self.clock.now, self.cfg.command_ttl_s)
        self.store.create_command(DEV, off, "api")
        return off["command_id"]

    def test_resync_does_not_relight_led_while_led_off_ack_is_late(self):
        self.proc.on_message(TOPIC_S, b"online")
        self.feed(0, 0)
        self.mail_cycle(10)
        self.proc.tick()
        off_id = self._user_takes_mail(20)
        self.proc.tick()
        self.proc.on_message(TOPIC_S, b"offline")                          # зв'язок зник раніше, ніж прийшов ACK
        self.clock.advance(20)
        self.proc.tick()
        self.assertEqual(self.store.get_command(off_id)["status"], "unknown")
        n_before = len(self.tr.sent)
        self.proc.on_message(TOPIC_S, b"online")                           # статус приходить раніше за ACK
        self.proc.on_message(TOPIC_A, ack_payload(off_id, t=self.clock.now))
        self.proc.tick()
        self.assertEqual([body["action"] for _, body, _ in self.tr.sent[n_before:]], ["led_off"])
        self.assertFalse(self.store.flags(DEV)["mail_waiting"])

    def test_resync_sends_led_on_if_led_off_never_left_the_server(self):
        self.proc.on_message(TOPIC_S, b"online")
        self.feed(0, 0)
        self.mail_cycle(10)
        self.proc.tick()
        self.proc.on_message(TOPIC_S, b"offline")
        self.tr.up = False
        off_id = self._user_takes_mail(20)
        self.clock.advance(20)                                             # led_off прострочилась, не відправившись
        self.proc.tick()
        self.assertEqual(self.store.get_command(off_id)["status"], "expired")
        self.proc.on_message(TOPIC_S, b"online")
        self.assertEqual(self.commands()[0]["action"], "led_on")

    def test_late_ack_of_old_led_off_keeps_newer_mail_waiting(self):
        self.feed(0, 0)
        self.mail_cycle(10)
        self.proc.tick()
        off_id = self._user_takes_mail(20)
        self.proc.tick()
        self.mail_cycle(40)                                                # нова пошта, а ACK на led_off ще немає
        self.proc.on_message(TOPIC_A, ack_payload(off_id, t=self.clock.now))
        self.assertEqual(self.store.get_command(off_id)["status"], "applied")
        self.assertTrue(self.store.flags(DEV)["mail_waiting"])


class TimeSyncTests(ProcessorBase):
    def test_time_request_is_answered_with_server_utc(self):
        res = self.proc.on_message(f"pzir/course/{DEV}/time_req", b'{"t0":1234}')
        self.assertEqual(res.outcome, "time")
        topic, body = self.tr.replies[0]
        self.assertEqual(topic, f"pzir/course/{DEV}/time")
        self.assertEqual(body, {"t0": 1234, "utc": to_iso(self.clock.now)})

    def test_bad_time_request_is_rejected(self):
        res = self.proc.on_message(f"pzir/course/{DEV}/time_req", b'{"t0":-1}')
        self.assertEqual(res.outcome, "rejected")
        self.assertEqual(self.tr.replies, [])


if __name__ == "__main__":
    unittest.main()
