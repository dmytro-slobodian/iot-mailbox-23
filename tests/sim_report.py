"""Підсумок прогону за базою обробника:  python -m tests.sim_report шлях.db"""
from __future__ import annotations

import sys
from collections import Counter

from server.latency import latency_report
from server.store import Store

DEV = "mailbox-23"


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    store = Store(sys.argv[1])
    events = store.events(DEV, 1000)
    print(f"Прийнятих подій пристрою: {len(events)}")
    print("  за давачами:", dict(Counter(e["sensor"] for e in events)))
    incidents = store.incidents(DEV, 1000)
    print("Інциденти:", dict(Counter(i["kind"] for i in incidents)))
    for i in reversed(incidents):
        if i["kind"] in ("seq_gap", "left_open", "short_open_ignored", "gap_rebaseline"):
            print("  ", i["at"], i["kind"], i["detail"])
    print("Відхилені повідомлення:", dict(Counter(r["reason"] for r in store.rejections(1000))))
    commands = list(reversed(store.commands(DEV, 1000)))
    print(f"Команди ({len(commands)}):")
    for c in commands:
        print(f"   {c['issued_at']} {c['action']:8} {c['status']:8} led={c['led_state']} {c['origin']}")
    report = latency_report(store, DEV, 1000)["summary"]
    print("Затримки, мс:")
    for name, row in report.items():
        print(f"   {name:16}", row)
    store.close()


if __name__ == "__main__":
    main()
