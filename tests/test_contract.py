"""Тести контракту повідомлень: тип, межі, unit, тема, час, розмір, ACK."""
import json
import unittest
from datetime import timedelta

from server.contract import (
    ContractError, new_command, parse_topic, parse_utc, to_iso, validate_ack, validate_event,
)
from tests.helpers import DEV, T0, ack_payload, event_payload


def reason_of(fn, *a, **k):
    with_exc = None
    try:
        fn(*a, **k)
    except ContractError as exc:
        with_exc = exc.reason
    return with_exc


class EventContractTests(unittest.TestCase):
    def v(self, payload, topic_dev=DEV, now=T0):
        return validate_event(topic_dev, payload, now)

    def test_valid_event_roundtrip(self):
        ev = self.v(event_payload(T0, 1, 7))
        self.assertEqual((ev.device_id, ev.value, ev.unit, ev.metric, ev.seq), (DEV, 1, "state", "contact_state", 7))
        self.assertEqual((ev.sensor, ev.boot), ("slot", 1))

    def test_value_as_text_is_rejected(self):                           # T5
        self.assertEqual(reason_of(self.v, event_payload(T0, value="open")), "bad_value")

    def test_value_bool_float_and_out_of_range_rejected(self):
        for bad in (True, 1.0, 2, -1, None, [1]):
            self.assertEqual(reason_of(self.v, event_payload(T0, value=bad)), "bad_value", bad)

    def test_unknown_unit_and_metric_rejected(self):                    # T5
        self.assertEqual(reason_of(self.v, event_payload(T0, 1, unit="C")), "bad_unit")
        self.assertEqual(reason_of(self.v, event_payload(T0, 1, metric="temperature")), "bad_metric")

    def test_topic_device_must_match_payload_device(self):              # T6
        p = event_payload(T0, 1, device="mailbox-99")
        self.assertEqual(reason_of(self.v, p, topic_dev=DEV), "device_mismatch")

    def test_unknown_and_missing_fields(self):
        self.assertEqual(reason_of(self.v, event_payload(T0, 1, extra="x")), "unknown_field")
        body = json.loads(event_payload(T0, 1))
        del body["event_id"]
        self.assertEqual(reason_of(self.v, json.dumps(body).encode()), "missing_field")

    def test_bad_json_nan_duplicates_and_size(self):
        self.assertEqual(reason_of(self.v, b"{not json"), "bad_json")
        self.assertEqual(reason_of(self.v, b'{"value": NaN}'), "bad_json")
        self.assertEqual(reason_of(self.v, b'{"a":1,"a":2}'), "bad_json")
        self.assertEqual(reason_of(self.v, b"[1,2]"), "not_object")
        self.assertEqual(reason_of(self.v, b" " * 2000), "too_large")
        self.assertEqual(reason_of(self.v, b"\xff\xfe"), "bad_json")

    def test_bad_event_id_schema_and_time(self):
        self.assertEqual(reason_of(self.v, event_payload(T0, 1, event_id="abc")), "bad_event_id")
        self.assertEqual(reason_of(self.v, event_payload(T0, 1, schema_version=1)), "bad_schema_version")
        self.assertEqual(reason_of(self.v, event_payload(T0, 1, observed_at="2026-11-27 20:00:00")), "bad_time")
        self.assertEqual(reason_of(self.v, event_payload(T0, 1, observed_at="2026-13-27T20:00:00Z")), "bad_time")
        self.assertEqual(reason_of(self.v, event_payload(T0, 1, observed_at="2026-11-27T20:00:00+02:00")), "bad_time")

    def test_stale_and_future_events(self):                             # T9
        old = event_payload(T0 - timedelta(hours=2), 1)
        self.assertEqual(reason_of(self.v, old), "stale")
        fut = event_payload(T0 + timedelta(minutes=5), 1)
        self.assertEqual(reason_of(self.v, fut), "future")
        self.assertEqual(self.v(event_payload(T0 - timedelta(minutes=30), 1)).value, 1)   # старе, але в межах політики

    def test_sensor_boot_and_uptime_validation(self):
        self.assertEqual(reason_of(self.v, event_payload(T0, 1, sensor="window")), "bad_sensor")
        self.assertEqual(reason_of(self.v, event_payload(T0, 1, boot=-1)), "bad_boot")
        self.assertEqual(reason_of(self.v, event_payload(T0, 1, uptime_ms="5")), "bad_uptime_ms")
        self.assertEqual(self.v(event_payload(T0, 1, sensor="door")).sensor, "door")

    def test_seq_validation(self):
        self.assertEqual(reason_of(self.v, event_payload(T0, 1, seq=-1)), "bad_seq")
        self.assertEqual(reason_of(self.v, event_payload(T0, 1, seq="3")), "bad_seq")


class TopicAckCommandTests(unittest.TestCase):
    def test_topic_parsing(self):
        self.assertEqual(parse_topic("pzir/course", f"pzir/course/{DEV}/telemetry"), (DEV, "telemetry"))
        for bad in ("pzir/course/x/telemetry", f"other/{DEV}/telemetry", f"pzir/course/{DEV}/telemetry/extra",
                    f"pzir/course/{DEV}/hack", "pzir/course/MAILBOX-23/ack"):
            self.assertEqual(reason_of(parse_topic, "pzir/course", bad), "bad_topic", bad)

    def test_ack_validation(self):
        a = validate_ack(DEV, ack_payload("cmd-1"))
        self.assertEqual((a.command_id, a.status, a.led_state), ("cmd-1", "applied", 0))
        self.assertEqual(reason_of(validate_ack, DEV, ack_payload("cmd-1", led=2)), "bad_led_state")
        self.assertEqual(reason_of(validate_ack, DEV, ack_payload("cmd-1", "done")), "bad_status")
        self.assertEqual(reason_of(validate_ack, DEV, ack_payload("bad id!")), "bad_command_id")
        self.assertEqual(reason_of(validate_ack, "mailbox-98", ack_payload("cmd-1")), "device_mismatch")

    def test_new_command_shape_and_expiry(self):
        c = new_command("led_on", T0, 10)
        self.assertEqual(set(c), {"command_id", "action", "issued_at", "expires_at"})
        self.assertEqual(parse_utc(c["expires_at"]) - parse_utc(c["issued_at"]), timedelta(seconds=10))
        self.assertEqual(reason_of(new_command, "open_door", T0, 10), "bad_action")

    def test_time_helpers_roundtrip(self):
        self.assertEqual(to_iso(T0), "2026-11-27T20:00:00.000Z")
        self.assertEqual(parse_utc("2026-11-27T20:00:00.250Z").microsecond, 250000)


if __name__ == "__main__":
    unittest.main()
