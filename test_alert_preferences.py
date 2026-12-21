import json
import os
import tempfile
import unittest
import urllib.parse
import urllib.request
import threading
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import alert_preferences as prefs
import server
import turkey_alert as alert

EMAIL = "test@example.com"
TOWN = "Arvada, Colorado"
OBS = {"subId": "S123", "locName": "Public park", "obsDt": "2026-12-20 12:00",
       "howMany": 2, "lat": 39.8, "lng": -105.1, "source": "ebird"}
BEFORE = datetime(2026, 12, 21, 12, 59, tzinfo=timezone.utc)  # 7:59 EST
AFTER = datetime(2026, 12, 21, 13, 5, tzinfo=timezone.utc)    # 8:05 EST
NEXT = datetime(2026, 12, 22, 13, 5, tzinfo=timezone.utc)


class RecapTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        folder = Path(directory.name)
        self.subscribers = str(folder / "subscribers.json")
        self.state = str(folder / "seen.json")
        self.queue = prefs.recap_path(self.state)
        self.subs = [{"email": EMAIL, "town": TOWN, "lat": 39.8, "lng": -105.1, "dist_km": 40},
                     {"email": EMAIL, "town": "Boulder, Colorado", "lat": 40, "lng": -105.3, "dist_km": 40}]
        prefs.atomic_json(self.subscribers, self.subs)
        for patcher in [
            patch.dict(os.environ, {"PREFERENCE_SECRET": "test-only-secret", "STATE_FILE": self.state,
                                    "RESEND_API_KEY": "test", "EBIRD_API_KEY": "test",
                                    "FROM_EMAIL": "sender@example.com", "APP_URL": "https://turkeyalert.com"}),
            patch.object(server, "SUBSCRIBERS_FILE", self.subscribers),
            patch.object(alert, "SUBSCRIBERS_FILE", self.subscribers),
            patch.object(alert, "STATE_FILE", self.state),
        ]:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.builder = lambda email, entries: alert.build_recap_payload(
            email, "sender@example.com", "https://turkeyalert.com", entries)
        self.send = Mock(return_value={"id": "test-send"})
        self.current = lambda email: prefs.frequency_for(server.load_subscribers(), email)

    def choose(self, frequency):
        return server.change_frequency(EMAIL, prefs.preference_token(EMAIL), frequency)

    def flush(self, now):
        prefs.flush_recaps(self.queue, self.current, self.builder, self.send, now)

    def test_preferences_signed_and_read_only_until_confirmed(self):
        self.assertEqual(self.current(EMAIL), "instant")
        link = prefs.preferences_url("https://turkeyalert.com", EMAIL)
        query = urllib.parse.parse_qs(urllib.parse.urlparse(link).query)
        token = query["token"][0]
        self.assertEqual(server.change_frequency(EMAIL, token)[1], 200)
        self.assertEqual(self.current(EMAIL), "instant")
        self.assertEqual(server.change_frequency(EMAIL, "fake", "daily")[1], 403)
        self.assertEqual(server.change_frequency(EMAIL, "💥", "daily")[1], 403)
        self.assertEqual(server.change_frequency("other@example.com", token, "daily")[1], 403)
        self.assertEqual(self.choose("invalid")[1], 400)
        self.assertEqual(self.choose("daily")[1], 200)
        self.assertEqual({s["frequency"] for s in server.load_subscribers()}, {"daily"})
        self.assertEqual(self.choose("instant")[1], 200)
        self.assertEqual(self.current(EMAIL), "instant")

    def test_one_daily_recap_across_towns_and_no_empty_email(self):
        self.choose("daily")
        prefs.enqueue_recap(self.queue, EMAIL, OBS, TOWN, BEFORE)
        prefs.enqueue_recap(self.queue, EMAIL, OBS, "Boulder, Colorado", BEFORE)
        another = dict(OBS, subId="S456", howMany=3, locName="Another park")
        prefs.enqueue_recap(self.queue, EMAIL, another, TOWN, BEFORE)
        self.flush(BEFORE)
        self.send.assert_not_called()
        self.flush(AFTER)
        self.send.assert_called_once()
        payload, key = self.send.call_args.args
        self.assertIn("2 new turkey sightings", payload["subject"])
        self.assertIn("Arvada, Colorado", payload["text"])
        self.assertIn("Boulder, Colorado", payload["text"])
        self.assertEqual(payload["text"].count("ebird.org/checklist/S123"), 1)
        self.assertIn("google.com/maps", payload["html"])
        self.assertIn("/preferences?", payload["html"])
        self.assertIn("Unsubscribe", payload["html"])
        self.assertTrue(key.startswith("daily-recap-"))
        # Same observation cannot be requeued by an interrupted poll.
        prefs.enqueue_recap(self.queue, EMAIL, OBS, TOWN, AFTER)
        self.flush(AFTER)
        self.flush(NEXT)
        self.send.assert_called_once()

    def test_next_day_and_retry_reuses_payload_and_idempotency_key(self):
        self.choose("daily")
        prefs.enqueue_recap(self.queue, EMAIL, OBS, TOWN, BEFORE)
        self.send.side_effect = [None, {"id": "retry"}, {"id": "next"}]
        self.flush(AFTER)
        self.assertEqual(self.send.call_count, 1)
        prefs.enqueue_recap(self.queue, EMAIL, dict(OBS, subId="S789"), TOWN, AFTER)
        self.flush(AFTER)
        self.assertEqual(self.send.call_args_list[0], self.send.call_args_list[1])
        self.flush(AFTER)
        self.assertEqual(self.send.call_count, 2)
        self.flush(NEXT)
        self.assertEqual(self.send.call_count, 3)
        self.assertIn("1 new turkey sighting", self.send.call_args.args[0]["subject"])
        self.assertIn("S789", self.send.call_args.args[0]["text"])

    def test_switch_to_instant_discards_pending(self):
        self.choose("daily")
        prefs.enqueue_recap(self.queue, EMAIL, OBS, TOWN, BEFORE)
        self.choose("instant")
        self.choose("daily")
        self.flush(AFTER)
        self.send.assert_not_called()

    def test_poll_separates_daily_subscribers_and_legacy_instant(self):
        self.choose("daily")
        other = {"email": "instant@example.com", "town": TOWN, "lat": 39.8, "lng": -105.1, "dist_km": 40}
        prefs.atomic_json(self.subscribers, server.load_subscribers() + [other])
        prefs.atomic_json(self.state, {"seen": ["39.8,-105.1:inat-seeded", "40.0,-105.3:inat-seeded"],
                                       "seeded_towns": ["39.8,-105.1", "40.0,-105.3"]})
        with patch.object(alert, "fetch_all_sightings", return_value=[OBS]), \
             patch.object(alert, "effective_radius_km", return_value=(40, False)), \
             patch.object(alert, "send_email", return_value={"id": "instant"}) as instant, \
             patch.object(alert, "flush_recaps"), patch.object(alert.time, "sleep"), \
             patch.object(alert.sys, "argv", ["turkey_alert.py"]):
            alert.main()
            instant.assert_called_once()
            self.assertEqual(instant.call_args.args[1], other["email"])
        state = prefs.read_json(self.queue, {})
        self.assertEqual(set(state[EMAIL]["pending"]), {"S123"})
        self.assertEqual(set(state[EMAIL]["pending"]["S123"]["towns"]), {TOWN, "Boulder, Colorado"})
        self.assertNotIn(other["email"], state)

    def test_email_footer_preferences_link(self):
        with patch.object(alert, "hosted_map_url", return_value=None):
            msg = alert.build_email_payload(EMAIL, "sender@example.com", "https://turkeyalert.com", OBS, TOWN)
        for key in ("html", "text"):
            self.assertIn("/preferences?", msg[key])
            self.assertIn("daily recap", msg[key].lower())
        self.assertIn("Every sighting", server.page())
        self.assertIn("Daily recap", server.page())

    def test_http_signup_and_preference_switch(self):
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        runner = threading.Thread(target=httpd.serve_forever, daemon=True)
        runner.start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        base = f"http://127.0.0.1:{httpd.server_port}"
        new_email = "new@example.com"

        def post(path, fields):
            req = urllib.request.Request(base + path, data=urllib.parse.urlencode(fields).encode())
            with urllib.request.urlopen(req, timeout=3) as resp:
                return resp.status, resp.read().decode()

        with patch.object(server, "geocode_town", return_value=("Charlotte, NC", 35.2, -80.8)), \
             patch.object(server, "choose_radius", return_value=40), \
             patch.object(server, "seed_town"), patch.object(server, "sync_resend_contact"), \
             patch.object(server, "send_welcome_email", return_value=True) as welcome:
            status, body = post("/subscribe", {"email": new_email, "place": "Charlotte, NC", "frequency": "daily"})
            self.assertEqual(status, 200)
            self.assertIn("daily recaps", body)
            self.assertEqual(self.current(new_email), "daily")
            self.assertEqual(welcome.call_args.args[3], "daily")
            # A duplicate signup cannot override a preference without a token.
            post("/subscribe", {"email": new_email, "place": "Charlotte, NC", "frequency": "instant"})
            self.assertEqual(self.current(new_email), "daily")
        url = prefs.preferences_url(base, new_email)
        with urllib.request.urlopen(url, timeout=3) as resp:
            self.assertIn("Save preference", resp.read().decode())
            self.assertEqual(resp.headers["Cache-Control"], "no-store")
        self.assertEqual(self.current(new_email), "daily")
        status, body = post("/preferences", {"email": new_email, "token": prefs.preference_token(new_email), "frequency": "instant"})
        self.assertEqual(status, 200)
        self.assertIn("Saved!", body)
        self.assertEqual(self.current(new_email), "instant")

    def test_dst(self):
        self.assertEqual(prefs.recap_due_day(datetime(2026, 7, 1, 11, 59, tzinfo=timezone.utc)), "2026-07-01")
        self.assertEqual(prefs.recap_due_day(datetime(2026, 7, 1, 12, 1, tzinfo=timezone.utc)), "2026-07-02")


if __name__ == "__main__":
    unittest.main()
