"""Протокол перевірок T1-T14: вхідна послідовність, початковий стан, очікуване та фактичне значення.

    python -m tests.protocol                  # друкує протокол
    python -m tests.protocol --json файл.json # додатково зберігає його у файл

Фактичні значення читаються з бази та відповідей обробника. Пристрій тут замінено двійником
(FakeAgent), тому це перевірка серверної логіки, а наскрізні докази дає прогін у SimulIDE.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import uuid
import warnings
from datetime import timedelta

from server.contract import new_command
from server.processor import Processor
from server.store import Store
from tests.helpers import (
    DEV, T0, TOPIC_A, TOPIC_T, FakeAgent, ack_payload, cleanup, event_payload, make_env,
)


class Env:
    def __init__(self):
        self.cfg, self.store, self.tr, self.clock, self.proc, self.path = make_env()
        self.seq = 0

    def at(self, seconds: float):
        self.clock.now = T0 + timedelta(seconds=seconds)
        return self.clock.now

    def feed(self, at_s: float, value: int, sensor: str = "slot"):
        t = self.at(at_s)
        self.seq += 1
        return self.proc.on_message(TOPIC_T, event_payload(t, value, self.seq, sensor=sensor))

    def cycle(self):
        self.feed(0, 0)
        self.feed(10, 1)
        return self.feed(13, 0)

    def commands(self) -> str:
        rows = list(reversed(self.store.commands(DEV, 100)))
        return ", ".join(f"{c['action']}/{c['status']}" for c in rows) or "немає"

    def status(self) -> str:
        return self.store.commands(DEV, 1)[0]["status"]

    def incidents(self, kind: str) -> int:
        return sum(1 for i in self.store.incidents(DEV, 100) if i["kind"] == kind)

    def agent_reply(self, agent: FakeAgent, delay_s: float = 0):
        body = self.tr.sent[-1][1]
        ack = agent.on_command(json.dumps(body), self.clock.now + timedelta(seconds=delay_s))
        return self.proc.on_message(TOPIC_A, ack)


def kinds(result) -> str:
    return ", ".join(a.kind for a in result.actions) or "немає"


def yes(value) -> str:
    return "так" if value else "ні"


def t1(e):
    e.cycle()
    e.proc.tick()
    return f"mail_event: {e.incidents('mail_event')}; команди: {e.commands()}"


def t2(e):
    for s in (0, 30, 60, 90):
        e.feed(s, 0)
    e.feed(100, 1)
    e.feed(100.5, 0)
    return f"short_open_ignored: {e.incidents('short_open_ignored')}; команди: {e.commands()}"


def t3(e):
    agent = FakeAgent()
    e.cycle()
    e.proc.tick()
    e.agent_reply(agent)
    e.store.create_command(DEV, new_command("led_off", e.clock.now, 10), "api")
    e.proc.tick()
    e.agent_reply(agent)
    return (f"команди: {e.commands()}; пошта чекає: {yes(e.store.flags(DEV)['mail_waiting'])}; "
            f"LED увімкнено: {yes(agent.led)}")


def t4(e):
    e.feed(0, 0)
    e.feed(10, 1)
    payload = event_payload(e.at(13), 0, 3, event_id=str(uuid.uuid4()))
    first = e.proc.on_message(TOPIC_T, payload)
    again = e.proc.on_message(TOPIC_T, payload)
    return f"{first.outcome}, {again.outcome}; подій: {e.store.count_events(DEV)}; команди: {e.commands()}"


def t5(e):
    e.feed(0, 0)
    res = e.proc.on_message(TOPIC_T, event_payload(e.at(1), "open", 2))
    return (f"{res.outcome} {res.detail}; стан щілини: {e.store.get_state(DEV, 'slot').door}; "
            f"подій: {e.store.count_events(DEV)}")


def t6(e):
    res = e.proc.on_message(TOPIC_T, event_payload(e.at(0), 1, 1, device="mailbox-99"))
    return f"{res.outcome} {res.detail}; подій: {e.store.count_events()}"


def t7(e):
    from fastapi.testclient import TestClient

    from server.api import create_app

    e.cycle()
    e.proc.tick()
    e.clock.advance(14)
    e.proc.tick()
    first = e.status()
    e.clock.advance(2)
    e.proc.tick()
    app = create_app(e.cfg)
    led = TestClient(app).get(f"/api/devices/{DEV}/state").json()["led"]
    app.state.store.close()
    return f"через 14 с: {first}; через 16 с: {e.status()}; LED в API: {led}"


def t8(e):
    e.cycle()
    e.tr.up = False
    e.proc.tick()
    e.proc.tick()
    down = f"{e.status()}, відправлено {len(e.tr.sent)}"
    e.tr.up = True
    e.clock.advance(3)
    e.proc.tick()
    e.proc.tick()
    return f"простій: {down}; після відновлення: {e.status()}, відправлено {len(e.tr.sent)}"


def t9(e):
    e.at(600)
    first = e.proc.on_message(TOPIC_T, event_payload(T0, 0, 1))
    late = e.store.latest_event(DEV)["late"]
    e.at(3 * 3600)
    second = e.proc.on_message(TOPIC_T, event_payload(T0 + timedelta(seconds=5), 1, 2))
    return f"10 хв: {first.outcome}, late: {yes(late)}; 3 год: {second.outcome} {second.detail}"


def t10(e):
    e.feed(0, 0)
    e.feed(10, 1)
    e.store.close()
    e.store = Store(e.path)
    e.proc = Processor(e.cfg, e.store, e.tr, e.clock)
    e.feed(14, 0)
    return (f"mail_event: {e.incidents('mail_event')}; подій: {e.store.count_events(DEV)}; "
            f"команди: {e.commands()}")


def t11(e):
    e.feed(0, 0)
    e.feed(10, 1)
    short = e.feed(10.999, 0)
    e.feed(20, 1)
    exact = e.feed(21, 0)
    return f"999 мс: {kinds(short)}; 1000 мс: {kinds(exact)}"


def t12(e):
    e.feed(0, 0)
    e.feed(10, 1)
    e.at(70)
    e.proc.tick()
    at_limit = e.incidents("left_open")
    e.at(70.001)
    e.proc.tick()
    return f"60,000 с: left_open {at_limit}; 60,001 с: left_open {e.incidents('left_open')}"


def t13(e):
    agent = FakeAgent()
    e.cycle()
    e.proc.tick()
    e.agent_reply(agent, delay_s=11)
    return f"статус команди: {e.status()}; LED увімкнено: {yes(agent.led)}"


def t14(e):
    e.feed(0, 0)
    e.feed(10, 1)
    e.seq += 1                                    # одне повідомлення загублено
    res = e.feed(14, 0)
    lost = next(a.detail["lost"] for a in res.actions if a.kind == "seq_gap")
    return f"seq_gap: втрачено {lost}; mail_event: {e.incidents('mail_event')}; команди: {e.commands()}"


CASES = [
    ("T1", "щілина: 0, 1 (3 с), 0", "порожня БД", "mail_event: 1; команди: led_on/sent", t1),
    ("T2", "0, три heartbeat, 1 на 500 мс, 0", "порожня БД", "short_open_ignored: 1; команди: немає", t2),
    ("T3", "цикл, ACK на led_on, команда led_off, ACK", "порожня БД",
     "команди: led_on/applied, led_off/applied; пошта чекає: ні; LED увімкнено: ні", t3),
    ("T4", "повідомлення про закриття двічі", "щілина відчинена",
     "accepted, duplicate; подій: 3; команди: led_on/created", t4),
    ("T5", "value = \"open\"", "щілина зачинена", "rejected bad_value; стан щілини: closed; подій: 1", t5),
    ("T6", "тема mailbox-23, у тілі mailbox-99", "порожня БД", "rejected device_mismatch; подій: 0", t6),
    ("T7", "цикл, ACK не надходить", "порожня БД", "через 14 с: sent; через 16 с: unknown; LED в API: unknown", t7),
    ("T8", "цикл, брокер недоступний, потім доступний", "порожня БД",
     "простій: created, відправлено 0; після відновлення: sent, відправлено 1", t8),
    ("T9", "подія віком 10 хв, потім віком 3 год", "порожня БД", "10 хв: accepted, late: так; 3 год: rejected stale", t9),
    ("T10", "0, 1, перезапуск обробника, 0", "порожня БД", "mail_event: 1; подій: 3; команди: led_on/created", t10),
    ("T11", "межа: відчинення 999 мс і 1000 мс", "щілина зачинена", "999 мс: short_open_ignored; 1000 мс: mail_event", t11),
    ("T12", "межа: відчинено 60,000 і 60,001 с", "щілина зачинена", "60,000 с: left_open 0; 60,001 с: left_open 1", t12),
    ("T13", "команда доходить до агента через 11 с (строк 10 с)", "led_on відправлена",
     "статус команди: expired; LED увімкнено: ні", t13),
    ("T14", "0, 1, одне повідомлення загублено, 0", "порожня БД", "seq_gap: втрачено 1; mail_event: 0; команди: немає", t14),
]


def run() -> list[dict]:
    results = []
    for ident, given, initial, expected, case in CASES:
        env = Env()
        try:
            actual = case(env)
        finally:
            cleanup(env.store, env.path)
        results.append({"id": ident, "input": given, "initial": initial, "expected": expected, "actual": actual,
                        "ok": actual == expected})
    return results


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--json", help="куди зберегти протокол")
    args = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    logging.disable(logging.CRITICAL)
    warnings.simplefilter("ignore")             # попередження бібліотек не належать до протоколу
    results = run()
    for r in results:
        print(f"{r['id']} (маршрут А). {r['input']}")
        print(f"  початковий стан: {r['initial']}")
        print(f"  очікувано: {r['expected']}")
        print(f"  фактично:  {r['actual']}  [{'збіг' if r['ok'] else 'НЕ ЗБІГАЄТЬСЯ'}]")
    passed = sum(r["ok"] for r in results)
    print(f"Підсумок: {passed} з {len(results)} збігаються з очікуваним.")
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(results, f, ensure_ascii=False, indent=1)
    sys.exit(0 if passed == len(results) else 1)


if __name__ == "__main__":
    main()
