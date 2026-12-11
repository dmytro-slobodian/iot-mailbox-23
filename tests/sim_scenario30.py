"""Прогін ≥ 30 подій у трьох режимах (норма / збій / відновлення): РЕАЛЬНИЙ код sketch.ino + РЕАЛЬНИЙ обробник.

Запуск:  python -m tests.sim_scenario30
Телеметрію генерує прошивка (хост-симуляція sketch.ino, див. firmware/host_tests/sim_sketch.cpp), а не Python-скрипт.
Python-сторона лише імітує оточення: відповідає на команди, втручається в мережу
(дубль повідомлення, пошкоджене повідомлення, обрив зв'язку) і перезапускає обробник.
Це НЕ запуск у Wokwi; прогін у Wokwi студент виконує окремо (docs/EVIDENCE.md).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from server.config import Config
from server.contract import new_command
from server.processor import Processor
from server.store import Store
from tests.helpers import DEV, FakeTransport
from tests.sim_firmware_e2e import HOST, ROOT, build

UTC = timezone.utc
BASE = datetime(2026, 11, 27, 20, 0, 0, tzinfo=UTC)
HIGH, LOW = 1, 0
A_END, B_END = 150_000, 300_000          # межі режимів, мс
OUTAGE = (380_000, 510_000)              # обрив зв'язку: повідомлення пристрою не доходять
END_MS = 600_000

# (мс, kind, v): kind 0 = пін геркона, 1 = SYNC (код дії сервера у словнику SYNC_ACTIONS)
PIN, SYNC = 0, 1
scenario: list[tuple[int, int, int]] = []
SYNC_ACTIONS: dict[int, str] = {}


def pin(at, v):
    scenario.append((at, PIN, v))


def sync(at, action):
    scenario.append((at, SYNC, 0))
    SYNC_ACTIONS[at] = action


def cycle(open_at, close_at):
    pin(open_at, HIGH)
    pin(close_at, LOW)


def bounce_open(at):
    for i, v in enumerate((HIGH, LOW, HIGH, LOW, HIGH)):
        pin(at + 3 * i, v)


def bounce_close(at):
    for i, v in enumerate((LOW, HIGH, LOW)):
        pin(at + 4 * i, v)


# ---- режим A: норма -------------------------------------------------------------------------
cycle(10_000, 12_000);   sync(14_000, "deliver")
cycle(35_000, 37_500);   sync(39_000, "deliver")
cycle(55_000, 57_000);   sync(59_000, "deliver")
sync(70_000, "operator_off")
cycle(90_000, 92_000);   sync(94_000, "deliver")
cycle(120_000, 123_000); sync(125_000, "deliver")
sync(140_000, "operator_off")
# ---- режим B: збій --------------------------------------------------------------------------
bounce_open(160_000); bounce_close(163_000); sync(165_000, "deliver")      # брязкіт геркона
for t, d in ((175_000, 400), (180_000, 300), (185_000, 500)):               # короткі відчинення
    cycle(t, t + d)
pin(200_000, HIGH); pin(270_000, LOW); sync(272_000, "deliver")             # відчинено 70 с
sync(290_000, "operator_off")
# ---- режим C: відновлення -------------------------------------------------------------------
sync(310_000, "restart")                                                    # перезапуск обробника
cycle(320_000, 322_000); sync(325_000, "deliver")
sync(330_000, "hold")                                                       # команда не доходить до пристрою
sync(360_000, "late")                                                       # пристрій отримує її після терміну
cycle(540_000, 542_000); sync(545_000, "deliver")                           # після обриву зв'язку


def mode_of(ms: int) -> str:
    return "A норма" if ms < A_END else ("B збій" if ms < B_END else "C відновлення")


def main() -> int:
    exe = build()
    fd, db = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    sc_fd, sc_path = tempfile.mkstemp(suffix=".txt")
    with os.fdopen(sc_fd, "w") as f:
        for at, kind, v in sorted(scenario):
            f.write(f"{at} {kind} {v}\n")

    cfg = Config(db_path=db, api_key="k", command_ttl_s=10)
    store, tr = Store(db), FakeTransport()
    st = {"now": BASE}
    proc = Processor(cfg, store, tr, lambda: st["now"])

    # Serial-вивід пристрою тут не потрібен; непрочитаний PIPE на Windows заблокував би процес
    p = subprocess.Popen([exe, str(int(BASE.timestamp() * 1000)), str(END_MS), sc_path], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8", bufsize=1)

    log: list[str] = []
    per_mode: dict[str, Counter] = defaultdict(Counter)
    sent_idx = 0
    held = None
    held_seen_unknown = False
    dup_done = bad_done = False
    last_tick = 0
    telemetry_total = 0
    led_events = []

    def tick_to(ms: int) -> None:
        nonlocal last_tick, held_seen_unknown
        while last_tick + 1000 <= ms:
            last_tick += 1000
            st["now"] = BASE + timedelta(milliseconds=last_tick)
            proc.tick(st["now"])
            if held and store.get_command(held["command_id"])["status"] == "unknown":
                held_seen_unknown = True

    def say(ms, text):
        log.append(f"t={ms/1000:7.1f}s [{mode_of(ms)[0]}] {text}")

    for line in p.stdout:
        parts = line.rstrip("\n").split("\t")
        if parts[0] == "PUB":
            ms, topic, qos, payload = int(parts[1]), parts[2], int(parts[3]), parts[5]
            tick_to(ms)
            st["now"] = BASE + timedelta(milliseconds=ms)
            kind = topic.rsplit("/", 1)[1]
            m = mode_of(ms)
            if kind == "telemetry":
                telemetry_total += 1
                per_mode[m]["подій від прошивки"] += 1
                if OUTAGE[0] <= ms < OUTAGE[1]:
                    per_mode[m]["втрачено в мережі"] += 1
                    say(ms, "telemetry  -> ВТРАЧЕНО (обрив зв'язку)")
                    continue
                res = proc.on_message(topic, payload.encode())
                per_mode[m][res.outcome] += 1
                for a in res.actions:
                    per_mode[m]["дія:" + a.kind] += 1
                say(ms, f"telemetry  -> {res.outcome} {[a.kind for a in res.actions] or res.detail}")
                if 160_000 <= ms < B_END and not dup_done:
                    dup_done = True
                    r2 = proc.on_message(topic, payload.encode())          # повторна доставка QoS 1
                    per_mode[m]["дубль (ін'єкція)"] += 1
                    per_mode[m]["дубль:" + r2.outcome] += 1
                    say(ms, f"telemetry  -> те саме повідомлення вдруге: {r2.outcome}")
                if ms >= 175_000 and ms < B_END and not bad_done:
                    bad_done = True
                    broken = payload.replace('"value":0', '"value":"zero"').replace('"value":1', '"value":"open"')
                    r3 = proc.on_message(topic, broken.encode())            # пошкоджене повідомлення
                    per_mode[m]["пошкоджене (ін'єкція)"] += 1
                    per_mode[m]["пошкоджене:" + r3.outcome] += 1
                    say(ms, f"telemetry  -> пошкоджене значення: {r3.outcome} ({r3.detail})")
            elif kind == "ack":
                if OUTAGE[0] <= ms < OUTAGE[1]:
                    continue
                res = proc.on_message(topic, payload.encode())
                body = json.loads(payload)
                per_mode[m]["ACK:" + body["status"]] += 1
                say(ms, f"ack {body['status']} -> {res.outcome}")
            else:
                proc.on_message(topic, payload.encode())
                say(ms, f"status {payload}")
        elif parts[0] == "LED":
            ms = int(parts[1])
            led_events.append((ms, int(parts[2])))
            say(ms, f"LED -> {'ON' if parts[2] == '1' else 'OFF'}")
        elif parts[0] == "SYNC":
            ms = int(parts[1])
            tick_to(ms)
            st["now"] = BASE + timedelta(milliseconds=ms)
            action = SYNC_ACTIONS[ms]
            reply = "NOCMD"
            if action == "restart":
                proc.store.close()
                store = Store(db)
                proc = Processor(cfg, store, tr, lambda: st["now"])          # новий процес, той самий файл БД
                say(ms, f"SERVER -> обробник перезапущено; mail_count у БД = {proc.store.get_state(DEV).mail_count}")
            elif action == "operator_off":
                cmd = new_command("led_off", st["now"], 10)
                store.create_command(DEV, cmd, "api")
                proc.tick(st["now"])
                say(ms, f"SERVER -> оператор: «пошту забрано» ({cmd['command_id']})")
            elif action == "hold":
                cmd = new_command("led_off", st["now"], 10)
                store.create_command(DEV, cmd, "api")
                proc.tick(st["now"])
                held = cmd
                sent_idx = len(tr.sent)                                       # цю команду пристрій НЕ отримує
                say(ms, f"SERVER -> команда {cmd['command_id']} відправлена, але до пристрою не дійшла")
            elif action == "late":
                reply = "CMD\t" + json.dumps(held, separators=(",", ":"))
                say(ms, "SERVER -> та сама команда доходить після закінчення терміну")
            if action in ("deliver", "operator_off"):
                new = tr.sent[sent_idx:]
                sent_idx = len(tr.sent)
                if new:
                    reply = "CMD\t" + json.dumps(new[-1][1], separators=(",", ":"))
                    say(ms, f"SERVER -> пристрою доставлено {new[-1][1]['action']} {new[-1][1]['command_id']}")
            p.stdin.write(reply + "\n")
            p.stdin.flush()
        elif parts[0] == "END":
            break
    p.stdin.close()
    p.wait(timeout=30)
    tick_to(END_MS)

    # ------------------------------------------------------------------------------ перевірки
    total = Counter()
    for c in per_mode.values():
        total.update(c)
    incidents = Counter(i["kind"] for i in store.incidents(DEV, 500))
    cmds = store.commands(DEV, 500) if hasattr(store, "commands") else []
    cmd_status = Counter(c["status"] for c in cmds)
    held_final = store.get_command(held["command_id"])["status"]
    state = store.get_state(DEV)
    accepted = total["accepted"]
    checks = []

    def check(name, ok, detail=""):
        checks.append((name, bool(ok), detail))

    check("подій від прошивки не менше 30", telemetry_total >= 30, f"{telemetry_total}")
    check("усі доставлені події прийняті (крім навмисних дубля й пошкодженого)",
          accepted + total["втрачено в мережі"] == telemetry_total, f"прийнято {accepted}, втрачено {total['втрачено в мережі']}")
    check("кількість mail_event = 9 (5 + 2 + 2 цикли)", total["дія:mail_event"] == 9, f"{total['дія:mail_event']}")
    check("3 короткі відчинення (< 1000 мс) проігноровано, подій «пошта» не створено", total["дія:short_open_ignored"] == 3,
          f"{total['дія:short_open_ignored']}")
    check("відчинено 70 с -> один інцидент left_open", incidents["left_open"] == 1, f"{dict(incidents)}")
    check("повторна доставка QoS 1 -> duplicate, зміни стану немає", total["дубль:duplicate"] == 1)
    check("пошкоджене повідомлення відхилено, стан не змінено", total["пошкоджене:rejected"] == 1)
    check("обрив зв'язку -> gap_rebaseline без вигаданої події", total["дія:gap_rebaseline"] == 1,
          f"{total['дія:gap_rebaseline']}")
    check("лічильник пошти після перезапуску обробника збережено й дорівнює 9", state.mail_count == 9, f"{state.mail_count}")
    check("команда без доставки пройшла через unknown", held_seen_unknown)
    check("запізнілий ACK уточнив unknown -> expired", held_final == "expired", held_final)
    check("кількість записів у БД = кількість прийнятих подій", store.count_events(DEV) == accepted,
          f"{store.count_events(DEV)} vs {accepted}")

    out = []
    out.append("=== ЖУРНАЛ ПРОГОНУ (прошивка sketch.ino в хост-симуляції + реальний обробник) ===")
    out.extend(log)
    out.append("")
    out.append("=== ПІДСУМОК ЗА РЕЖИМАМИ ===")
    keys = ["подій від прошивки", "accepted", "втрачено в мережі", "дубль (ін'єкція)", "пошкоджене (ін'єкція)",
            "дія:mail_event", "дія:short_open_ignored", "дія:gap_rebaseline", "ACK:applied", "ACK:expired"]
    out.append("режим".ljust(16) + "".join(k[:18].rjust(20) for k in keys))
    for m in ("A норма", "B збій", "C відновлення"):
        out.append(m.ljust(16) + "".join(str(per_mode[m][k]).rjust(20) for k in keys))
    out.append("разом".ljust(16) + "".join(str(total[k]).rjust(20) for k in keys))
    out.append(f"інциденти: {dict(incidents)};  події в БД: {store.count_events(DEV)};  mail_count: {state.mail_count}")
    out.append("")
    out.append("=== ПЕРЕВІРКИ ===")
    failed = 0
    for name, ok, detail in checks:
        out.append(f"[{'OK ' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail else ""))
        failed += not ok
    out.append(f"\nПідсумок: {len(checks) - failed}/{len(checks)} перевірок пройдено")
    print("\n".join(out))
    for fpath in (sc_path,):
        os.remove(fpath)
    store.close()
    for s in ("", "-wal", "-shm"):
        try:
            os.remove(db + s)
        except FileNotFoundError:
            pass
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
