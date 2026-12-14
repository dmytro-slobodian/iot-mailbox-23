"""Тести HTTP API (розділ 6.4 методички): 200/null, 404, валідація limit, запис команд із ключем."""
import unittest
from datetime import timedelta

from tests.helpers import DEV, T0, TOPIC_T, cleanup, event_payload, make_client, make_env


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.cfg, self.store, self.tr, self.clock, self.proc, self.path = make_env()
        self.addCleanup(cleanup, self.store, self.path)
        self.api = make_client(self, self.cfg)

    def feed(self, at_s, value, seq):
        t = T0 + timedelta(seconds=at_s)
        self.clock.now = t
        self.proc.on_message(TOPIC_T, event_payload(t, value, seq))

    def test_latest_is_200_null_for_known_device_without_events(self):
        r = self.api.get(f"/api/devices/{DEV}/latest")
        self.assertEqual((r.status_code, r.json()), (200, None))

    def test_unknown_device_is_404_and_bad_id_is_422(self):
        self.assertEqual(self.api.get("/api/devices/mailbox-77/latest").status_code, 404)
        self.assertEqual(self.api.get("/api/devices/BAD_ID!/latest").status_code, 422)
        self.assertEqual(self.api.get("/api/nothing").status_code, 404)

    def test_events_limit_validation_and_chronological_order(self):
        for i in range(5):
            self.feed(i * 10, i % 2, i)
        self.assertEqual(self.api.get(f"/api/devices/{DEV}/events?limit=0").status_code, 422)
        self.assertEqual(self.api.get(f"/api/devices/{DEV}/events?limit=101").status_code, 422)
        self.assertEqual(self.api.get(f"/api/devices/{DEV}/events?limit=abc").status_code, 422)
        rows = self.api.get(f"/api/devices/{DEV}/events?limit=3").json()
        self.assertEqual([r["seq"] for r in rows], [2, 3, 4])             # останні 3, від старішої до новішої
        self.assertEqual(self.api.get(f"/api/devices/{DEV}/latest").json()["seq"], 4)

    def test_sql_injection_in_path_is_not_executed(self):
        r = self.api.get(f"/api/devices/{DEV}';DROP TABLE events;--/latest")
        self.assertIn(r.status_code, (404, 422))
        self.assertEqual(self.api.get(f"/api/devices/{DEV}/latest").status_code, 200)

    def test_state_shows_origin_door_and_mail(self):
        self.feed(0, 0, 1)
        self.feed(10, 1, 2)
        self.feed(14, 0, 3)
        st = self.api.get(f"/api/devices/{DEV}/state").json()
        self.assertEqual((st["sensors"]["slot"]["door"], st["mail_waiting"], st["mail_count"], st["data_origin"]),
                         ("closed", True, 1, "simulated"))
        self.assertEqual(st["led"], "unknown")                             # LED не підтверджено ACK

    def test_post_command_requires_key_and_valid_action(self):
        url = f"/api/devices/{DEV}/commands"
        self.assertEqual(self.api.post(url, json={"action": "led_off"}).status_code, 401)
        self.assertEqual(self.api.post(url, json={"action": "led_off"}, headers={"X-API-Key": "wrong"}).status_code, 401)
        self.assertEqual(self.api.post(url, json={"action": "open_door"}, headers={"X-API-Key": "test-key"}).status_code, 422)
        r = self.api.post(url, json={"action": "led_off"}, headers={"X-API-Key": "test-key"})
        self.assertEqual(r.status_code, 202)
        cid = r.json()["command_id"]
        self.assertEqual(self.api.get(f"{url}/{cid}").json()["status"], "created")
        self.proc.tick(self.clock.now)                                     # outbox публікує команду
        self.assertEqual(self.api.get(f"{url}/{cid}").json()["status"], "sent")
        self.assertEqual(self.tr.sent[-1][1]["action"], "led_off")

    def test_write_api_disabled_without_configured_key(self):
        from server.config import Config
        api = make_client(self, Config(db_path=self.path))
        r = api.post(f"/api/devices/{DEV}/commands", json={"action": "led_on"}, headers={"X-API-Key": "x"})
        self.assertEqual(r.status_code, 403)

    def test_panel_is_served(self):
        r = self.api.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Поштова скринька", r.text)


if __name__ == "__main__":
    unittest.main()
