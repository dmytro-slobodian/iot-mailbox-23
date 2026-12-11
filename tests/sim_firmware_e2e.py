"""Наскрізна перевірка РЕАЛЬНОГО коду sketch.ino (хост-симуляція) із РЕАЛЬНИМ серверним обробником.

Запуск (з кореня проєкту):  python -m tests.sim_firmware_e2e
Збирає firmware/host_tests/sim_sketch.cpp, проганяє сценарій і звіряє обидві сторони контракту:
  * телеметрія прошивки проходить серверну валідацію;
  * брязкіт геркона не створює зайвих подій (дебаунс);
  * цикл closed->open->closed >= 1 с дає mail_event і команду led_on;
  * прошивка застосовує команду, а ACK надсилає ПІСЛЯ застосування;
  * повторна команда не виконується вдруге; прострочена не виконується взагалі.
Це хост-симуляція логіки, а не запуск на Wokwi: запуск у Wokwi описано в docs/RUN_WINDOWS.md, журнал - docs/evidence/windows/emqx_wokwi_run_30.log.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone

from server.config import Config
from server.contract import new_command, to_iso
from server.processor import Processor
from server.store import Store
from tests.helpers import DEV, FakeTransport

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOST = os.path.join(ROOT, "firmware", "host_tests")
UTC = timezone.utc
BASE = datetime(2026, 11, 27, 20, 0, 0, tzinfo=UTC)


def find_vcvars() -> str | None:
    """Шлях до vcvars64.bat встановленої Visual Studio (Windows) або None."""
    vswhere = os.path.join(os.environ.get("ProgramFiles(x86)", ""), "Microsoft Visual Studio", "Installer", "vswhere.exe")
    if not os.path.isfile(vswhere):
        return None
    out = subprocess.run([vswhere, "-latest", "-products", "*", "-property", "installationPath"],
                         capture_output=True, text=True, errors="replace").stdout.strip()
    bat = os.path.join(out, "VC", "Auxiliary", "Build", "vcvars64.bat")
    return bat if out and os.path.isfile(bat) else None


def build() -> str:
    """Збирає хост-симуляцію: g++, а якщо його немає (Windows) — компілятором MSVC."""
    out_dir = tempfile.mkdtemp(prefix="sim_sketch_")
    exe = os.path.join(out_dir, "sim_sketch.exe" if os.name == "nt" else "sim_sketch")
    src = os.path.join(HOST, "sim_sketch.cpp")
    includes = [os.path.join(HOST, "stubs"), os.path.join(ROOT, "firmware", "wokwi")]
    if shutil.which("g++"):
        flags = [x for inc in includes for x in ("-I", inc)]
        subprocess.run(["g++", "-std=gnu++11", "-O0", "-Wall", "-Wno-unused-function", *flags, src, "-o", exe], check=True)
        return exe
    vcvars = find_vcvars()
    if vcvars is None:
        raise SystemExit("Потрібен компілятор C++: g++ або Visual Studio з компонентом C++")
    flags = " ".join(f'/I "{inc}"' for inc in [os.path.join(HOST, "stubs_msvc"), *includes])
    cmd = (f'call "{vcvars}" >nul 2>&1 && cl /nologo /std:c++17 /utf-8 /EHsc /D_CRT_SECURE_NO_WARNINGS '
           f'{flags} "{src}" /Fe:"{exe}"')
    subprocess.run(cmd, shell=True, check=True, cwd=out_dir, stdout=subprocess.DEVNULL)
    return exe


def main() -> int:
    exe = build()
    fd, db = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    cfg = Config(db_path=db, api_key="k", command_ttl_s=10)
    store, tr = Store(db), FakeTransport()
    state = {"now": BASE}
    proc = Processor(cfg, store, tr, lambda: state["now"])

    # stderr пристрою — у файл: непрочитаний PIPE на Windows (буфер 4 КБ) блокує дочірній процес
    errf = tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace")
    p = subprocess.Popen([exe, str(int(BASE.timestamp() * 1000)), "65000"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=errf, text=True, encoding="utf-8", bufsize=1)
    log, leds, pubs = [], [], []
    syncs = 0
    first_cmd = None
    sent_idx = 0
    checks: list[tuple[str, bool, str]] = []

    def check(name, ok, detail=""):
        checks.append((name, bool(ok), detail))

    for line in p.stdout:
        line = line.rstrip("\n")
        parts = line.split("\t")
        if parts[0] == "PUB":
            ms, topic, qos, retained, payload = int(parts[1]), parts[2], int(parts[3]), parts[4], parts[5]
            state["now"] = BASE + timedelta(milliseconds=ms)
            res = proc.on_message(topic, payload.encode())
            kind = topic.rsplit("/", 1)[1]
            pubs.append((ms, kind, qos, payload, res))
            log.append(f"t={ms/1000:7.3f}s  {kind:9s} qos={qos}  -> {res.outcome} {[a.kind for a in res.actions] or res.detail}")
        elif parts[0] == "LED":
            leds.append((int(parts[1]), int(parts[2])))
            log.append(f"t={int(parts[1])/1000:7.3f}s  LED       -> {'ON' if parts[2] == '1' else 'OFF'}")
        elif parts[0] == "SYNC":
            ms = int(parts[1])
            state["now"] = BASE + timedelta(milliseconds=ms)
            syncs += 1
            proc.tick(state["now"])
            if syncs == 1:
                new = tr.sent[sent_idx:]
                sent_idx = len(tr.sent)
                first_cmd = new[-1][1] if new else None
                reply = "CMD\t" + json.dumps(first_cmd, separators=(",", ":")) if first_cmd else "NOCMD"
                log.append(f"t={ms/1000:7.3f}s  SERVER    -> command {first_cmd['command_id'] if first_cmd else None}")
            elif syncs == 2:
                reply = "CMD\t" + json.dumps(first_cmd, separators=(",", ":"))          # дубль
                log.append(f"t={ms/1000:7.3f}s  SERVER    -> повтор того самого command_id")
            else:
                old = new_command("led_off", state["now"] - timedelta(seconds=60), 10)  # термін минув 50 с тому
                store.create_command(DEV, old, "api")
                store.mark_sent(old["command_id"], state["now"])
                expired_id = old["command_id"]
                reply = "CMD\t" + json.dumps(old, separators=(",", ":"))
                log.append(f"t={ms/1000:7.3f}s  SERVER    -> прострочена команда {expired_id}")
            p.stdin.write(reply + "\n")
            p.stdin.flush()
        elif parts[0] == "END":
            break
    p.stdin.close()
    p.wait(timeout=10)
    errf.seek(0)
    err = errf.read()
    errf.close()

    telemetry = [x for x in pubs if x[1] == "telemetry"]
    acks = [x for x in pubs if x[1] == "ack"]
    heartbeat_lines = [l for l in err.splitlines() if "heartbeat" in l]

    check("усі телеметрії прошивки прийняті сервером", all(x[4].outcome == "accepted" for x in telemetry),
          f"{len(telemetry)} повідомлень; відхилено: {[x[4].detail for x in telemetry if x[4].outcome != 'accepted']}")
    changes = [l for l in err.splitlines() if "[evt] change" in l]
    check("брязкіт відсікається: рівно 4 стабільні зміни (open, closed, короткий open, closed)", len(changes) == 4, f"зафіксовано змін: {len(changes)}")
    check("QoS 1 для телеметрії й ACK", all(x[2] == 1 for x in telemetry + acks))
    kinds = [a.kind for x in telemetry for a in x[4].actions]
    check("рівно один mail_event (цикл 3 с)", kinds.count("mail_event") == 1, f"дії: {kinds}")
    check("коротке відчинення 400 мс ігнорується", kinds.count("short_open_ignored") == 1)
    check("сервер створив одну команду led_on", first_cmd is not None and first_cmd["action"] == "led_on")
    check("LED увімкнено рівно один раз (дубль і прострочена не змінили вихід)", [v for _, v in leds] == [1], f"LED: {leds}")
    check("три ACK: applied, applied (дубль), expired",
          [json.loads(x[3])["status"] for x in acks] == ["applied", "applied", "expired"],
          f"{[json.loads(x[3])['status'] for x in acks]}")
    check("ACK після застосування (LED раніше за ACK)", bool(leds) and bool(acks) and leds[0][0] <= acks[0][0])
    check("сервер: команда led_on -> applied", first_cmd is not None and store.get_command(first_cmd["command_id"])["status"] == "applied")
    check("сервер: прострочена -> expired", store.get_command(expired_id)["status"] == "expired")
    check("2 heartbeat за 65 с (інтервал 30 с)", len(heartbeat_lines) == 2, f"heartbeat: {len(heartbeat_lines)}")
    check("значення часу observed_at має мілісекунди й суфікс Z",
          all(json.loads(x[3])["observed_at"].endswith("Z") and "." in json.loads(x[3])["observed_at"] for x in telemetry))
    seqs = [json.loads(x[3])["seq"] for x in telemetry]
    check("seq зростає без пропусків", seqs == list(range(1, len(seqs) + 1)), f"{seqs}")
    ids = [json.loads(x[3])["event_id"] for x in telemetry]
    check("event_id унікальні", len(set(ids)) == len(ids))

    print("\n=== ЖУРНАЛ ЦИКЛУ (хост-симуляція sketch.ino + реальний обробник) ===")
    print("\n".join(log))
    print("\n=== ПЕРЕВІРКИ ===")
    failed = 0
    for name, ok, detail in checks:
        print(f"[{'OK ' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail and not ok else ""))
        failed += not ok
    print(f"\nПідсумок: {len(checks) - failed}/{len(checks)} перевірок пройдено")
    store.close()
    for s in ("", "-wal", "-shm"):
        try:
            os.remove(db + s)
        except FileNotFoundError:
            pass
    if failed:
        print("\n--- stderr пристрою ---\n" + err)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
