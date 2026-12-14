"""Правило варіанта 23 «Поштова скринька» — чисті функції без БД і MQTT.

Подія (mail_event) = повний цикл  closed -> open -> closed.
Часові умови (розділ 3.4 методички):
  * цикл рахується, лише якщо дверцята були відчинені >= min_open_ms (межа ВКЛЮЧАЄ рівність);
  * відчинено довше max_open_s (строго >) -> одноразове попередження left_open;
  * пауза між подіями довша за gap_limit_s -> стан невідомий: перебазування без події,
    бо "пропущені події не рахуються як нормальні".
Однакові послідовні значення (heartbeat) подією не є.

Правило застосовується окремо до кожного з двох давачів. Пропуски повідомлень виявляються
за полями boot і seq (seq_status): якщо номер пропущено, стан обох давачів вважається невідомим.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from typing import NamedTuple

UNKNOWN, CLOSED, OPEN = "unknown", "closed", "open"


@dataclass(frozen=True)
class PolicyConfig:
    min_open_ms: int = 1000
    max_open_s: int = 60
    gap_limit_s: int = 120


@dataclass(frozen=True)
class DoorState:
    door: str = UNKNOWN
    opened_at: datetime | None = None
    last_observed_at: datetime | None = None
    left_open_notified: bool = False
    mail_count: int = 0


class Action(NamedTuple):
    kind: str            # baseline | opened | mail_event | short_open_ignored | gap_rebaseline | left_open
    detail: dict


def seq_status(last_boot: int | None, last_seq: int | None, boot: int, seq: int) -> tuple[str, int]:
    """Порівнює номер повідомлення з попереднім. Повертає (first|restart|ok|gap|old, скільки втрачено).

    seq починається з 1 після кожного запуску, тому для first/restart втрачено seq-1 повідомлень.
    """
    if last_boot is None or last_seq is None:
        return "first", 0
    if boot != last_boot:
        return "restart", max(seq - 1, 0)
    if seq <= last_seq:
        return "old", 0
    lost = seq - last_seq - 1
    return ("gap", lost) if lost else ("ok", 0)


def is_out_of_order(state: DoorState, observed_at: datetime) -> bool:
    """Час події не більший за останній оброблений -> порядок порушено."""
    return state.last_observed_at is not None and observed_at <= state.last_observed_at


def advance(
    state: DoorState, value: int, observed_at: datetime, cfg: PolicyConfig
) -> tuple[DoorState, list[Action]]:
    """value: 1 = відчинено, 0 = зачинено. Повертає новий стан і дії."""
    new_door = OPEN if value == 1 else CLOSED

    # Перший запис: фіксуємо базовий стан, подію не створюємо.
    if state.door == UNKNOWN or state.last_observed_at is None:
        opened = observed_at if new_door == OPEN else None
        return (
            replace(state, door=new_door, opened_at=opened, last_observed_at=observed_at, left_open_notified=False),
            [Action("baseline", {"door": new_door})],
        )

    gap_s = (observed_at - state.last_observed_at).total_seconds()
    if gap_s > cfg.gap_limit_s:
        opened = observed_at if new_door == OPEN else None
        return (
            replace(state, door=new_door, opened_at=opened, last_observed_at=observed_at, left_open_notified=False),
            [Action("gap_rebaseline", {"gap_s": round(gap_s, 3), "door": new_door})],
        )

    # Той самий стан (heartbeat): лише оновлюємо час.
    if new_door == state.door:
        return replace(state, last_observed_at=observed_at), []

    if new_door == OPEN:  # closed -> open
        return (
            replace(state, door=OPEN, opened_at=observed_at, last_observed_at=observed_at, left_open_notified=False),
            [Action("opened", {"opened_at": observed_at})],
        )

    # open -> closed: завершення циклу
    assert state.opened_at is not None
    duration_ms = int(round((observed_at - state.opened_at).total_seconds() * 1000))
    closed_state = replace(
        state, door=CLOSED, opened_at=None, last_observed_at=observed_at, left_open_notified=False
    )
    detail = {"opened_at": state.opened_at, "closed_at": observed_at, "duration_ms": duration_ms}
    if duration_ms >= cfg.min_open_ms:
        return replace(closed_state, mail_count=state.mail_count + 1), [Action("mail_event", detail)]
    return closed_state, [Action("short_open_ignored", detail)]


def check_timeout(state: DoorState, now: datetime, cfg: PolicyConfig) -> tuple[DoorState, list[Action]]:
    """Часова умова без нових подій: дверцята відчинені задовго."""
    if state.door == OPEN and not state.left_open_notified and state.opened_at is not None:
        open_for = (now - state.opened_at).total_seconds()
        if open_for > cfg.max_open_s:
            return replace(state, left_open_notified=True), [Action("left_open", {"open_for_s": round(open_for, 3)})]
    return state, []
