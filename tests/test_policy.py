"""Тести чистого правила (server/policy.py): межі, гістерезис часу, відсутні дані."""
import unittest
from datetime import timedelta

from server.policy import (
    CLOSED, OPEN, UNKNOWN, DoorState, PolicyConfig, advance, check_timeout, is_out_of_order, seq_status,
)
from tests.helpers import T0

CFG = PolicyConfig(min_open_ms=1000, max_open_s=60, gap_limit_s=120)


def run(seq):
    """seq: список (секунди_від_T0, value). Повертає (стан, [усі дії])."""
    st, acts = DoorState(), []
    for sec, val in seq:
        st, a = advance(st, val, T0 + timedelta(seconds=sec), CFG)
        acts += a
    return st, acts


def kinds(acts):
    return [a.kind for a in acts]


class PolicyTests(unittest.TestCase):
    def test_full_cycle_creates_exactly_one_mail_event(self):          # T1
        st, acts = run([(0, 0), (10, 1), (13, 0)])
        self.assertEqual(kinds(acts), ["baseline", "opened", "mail_event"])
        self.assertEqual(st.door, CLOSED)
        self.assertEqual(st.mail_count, 1)
        self.assertEqual(acts[-1].detail["duration_ms"], 3000)

    def test_boundary_min_open_is_inclusive(self):                      # T2
        _, at_limit = run([(0, 0), (10, 1), (11, 0)])                   # рівно 1000 мс
        self.assertIn("mail_event", kinds(at_limit))
        st = DoorState()
        st, _ = advance(st, 0, T0, CFG)
        st, _ = advance(st, 1, T0 + timedelta(seconds=10), CFG)
        st, acts = advance(st, 0, T0 + timedelta(seconds=10, milliseconds=999), CFG)  # 999 мс
        self.assertEqual(kinds(acts), ["short_open_ignored"])
        self.assertEqual(st.mail_count, 0)

    def test_heartbeat_same_state_is_not_an_event(self):
        st, acts = run([(0, 0), (30, 0), (60, 0), (90, 0)])
        self.assertEqual(kinds(acts), ["baseline"])
        self.assertEqual(st.mail_count, 0)

    def test_open_without_close_is_not_a_mail_event(self):
        st, acts = run([(0, 0), (10, 1), (40, 1)])
        self.assertNotIn("mail_event", kinds(acts))
        self.assertEqual(st.door, OPEN)

    def test_two_cycles_two_events(self):
        st, acts = run([(0, 0), (10, 1), (13, 0), (30, 1), (35, 0)])
        self.assertEqual(kinds(acts).count("mail_event"), 2)
        self.assertEqual(st.mail_count, 2)

    def test_left_open_fires_once_and_strictly_after_limit(self):       # часова умова
        st, _ = run([(0, 0), (10, 1)])
        st, acts = check_timeout(st, T0 + timedelta(seconds=70), CFG)    # рівно 60 с відкритості
        self.assertEqual(acts, [])
        st, acts = check_timeout(st, T0 + timedelta(seconds=70, milliseconds=1), CFG)
        self.assertEqual(kinds(acts), ["left_open"])
        st, acts = check_timeout(st, T0 + timedelta(seconds=500), CFG)   # повторно не спрацьовує
        self.assertEqual(acts, [])

    def test_left_open_flag_resets_after_close_and_cycle_still_counts(self):
        st, _ = run([(0, 0), (10, 1)])
        st, _ = check_timeout(st, T0 + timedelta(seconds=100), CFG)
        st, acts = advance(st, 0, T0 + timedelta(seconds=105), CFG)
        self.assertEqual(kinds(acts), ["mail_event"])
        self.assertFalse(st.left_open_notified)

    def test_gap_resets_state_instead_of_inventing_event(self):         # пропущені дані != норма
        st, acts = run([(0, 0), (10, 1), (10 + 600, 0)])                  # пауза 10 хв між open і closed
        self.assertEqual(kinds(acts), ["baseline", "opened", "gap_rebaseline"])
        self.assertEqual(st.mail_count, 0)
        self.assertEqual(st.door, CLOSED)

    def test_first_event_open_gives_baseline_only(self):
        st, acts = run([(0, 1)])
        self.assertEqual(kinds(acts), ["baseline"])
        self.assertEqual(st.door, OPEN)
        _, acts2 = advance(st, 0, T0 + timedelta(seconds=5), CFG)
        self.assertEqual(kinds(acts2), ["mail_event"])                    # тривалість — від першого спостереження

    def test_seq_status_finds_lost_messages(self):
        self.assertEqual(seq_status(None, None, 1, 5), ("first", 0))
        self.assertEqual(seq_status(1, 5, 1, 6), ("ok", 0))
        self.assertEqual(seq_status(1, 5, 1, 9), ("gap", 3))
        self.assertEqual(seq_status(1, 5, 1, 5), ("old", 0))
        self.assertEqual(seq_status(1, 5, 2, 1), ("restart", 0))
        self.assertEqual(seq_status(1, 5, 2, 3), ("restart", 2))       # перші повідомлення запуску загублено

    def test_out_of_order_detection(self):
        st, _ = run([(0, 0), (10, 1)])
        self.assertTrue(is_out_of_order(st, T0 + timedelta(seconds=10)))
        self.assertTrue(is_out_of_order(st, T0 + timedelta(seconds=9)))
        self.assertFalse(is_out_of_order(st, T0 + timedelta(seconds=11)))
        self.assertFalse(is_out_of_order(DoorState(), T0))
        self.assertEqual(DoorState().door, UNKNOWN)


if __name__ == "__main__":
    unittest.main()
