import io
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from PIL import Image
import alert_maps
import alert_preferences as prefs
import daily_recaps as daily
import server
import turkey_alert as alert

EMAIL = "test@example.com"
ARVADA = {"email": EMAIL, "town": "Arvada, CO", "lat": 39.8, "lng": -105.1, "dist_km": 40, "frequency": "daily"}
BOULDER = dict(ARVADA, town="Boulder, CO", lat=40.0, lng=-105.3)
BEFORE = datetime(2026, 12, 21, 23, 59, tzinfo=timezone.utc)
AFTER = datetime(2026, 12, 22, 0, 1, tzinfo=timezone.utc)
CUTOFF = datetime(2026, 12, 22, 0, 0, tzinfo=timezone.utc)


def obs(sid, dt, **kwargs):
    return {"subId":sid, "source":"ebird", "obsDt":dt, "locName":"Public park",
            "lat":39.8,"lng":-105.1,"howMany":2, **kwargs}


class DailyRecapTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = str(Path(temp.name) / "daily_recaps.json")
        self.rows = [ARVADA.copy(), BOULDER.copy()]
        self.fetch = Mock(return_value=[obs("S1", "2026-12-21 16:30"),
            obs("S2", "2026-12-20 17:01", lat=40.0),
            obs("old", "2026-12-20 16:59"), obs("boundary_start", "2026-12-20 17:00"),
            obs("future", "2026-12-21 17:01")])
        self.builder = Mock(side_effect=lambda email, entries: {"to": [email], "entries": entries})
        self.send = Mock(return_value={"id":"test-send"})
        self.run_recaps = lambda now: daily.run_due(self.path, lambda: self.rows, self.fetch,
                                             self.builder, self.send, now)

    def test_local_time_and_24_hour_filter_dedupe(self):
        self.assertEqual(daily.subscriber_zone(self.rows).key, "America/Denver")
        self.assertEqual(daily.cutoff_for(AFTER, daily.subscriber_zone(self.rows)), CUTOFF)
        self.run_recaps(BEFORE)
        self.send.assert_not_called()
        self.fetch.assert_not_called()
        self.run_recaps(AFTER)
        self.send.assert_called_once()
        payload, key = self.send.call_args.args
        self.assertEqual({e["obs"]["subId"] for e in payload["entries"]}, {"S1", "S2"})
        self.assertEqual(set(payload["entries"][0]["towns"]), {"Arvada, CO","Boulder, CO"})
        self.assertEqual(self.fetch.call_args.args[3:], (CUTOFF-timedelta(hours=24), CUTOFF))
        self.assertTrue(key.startswith("daily-local-"))
        self.run_recaps(AFTER + timedelta(hours=1))
        self.send.assert_called_once()

    def test_timezone_dst_and_az_no_dst(self):
        summer = datetime(2026, 7, 1, 23, 1, tzinfo=timezone.utc)
        denver = daily.timezone_at(39.8,-105.1)
        phoenix = daily.timezone_at(33.4484,-112.074)
        east = daily.timezone_at(35.2271,-80.8431)
        self.assertEqual(daily.cutoff_for(summer, denver).hour, 23)
        self.assertEqual(daily.cutoff_for(summer, phoenix).hour, 0)
        self.assertEqual(daily.cutoff_for(summer, east).hour, 21)

    def test_retry_exact_batch_no_new_fetch(self):
        self.send.side_effect = [None, {"id":"retry"}]
        self.run_recaps(AFTER)
        self.assertEqual(self.send.call_count, 1)
        calls = self.fetch.call_count
        self.run_recaps(AFTER+timedelta(minutes=1))
        self.assertEqual(self.send.call_args_list[0], self.send.call_args_list[1])
        self.assertEqual(self.fetch.call_count, calls)
        self.run_recaps(AFTER+timedelta(minutes=2))
        self.assertEqual(self.send.call_count, 2)

    def test_no_empty_recaps_and_opt_in_after_cutoff(self):
        self.fetch.return_value = []
        self.run_recaps(AFTER)
        self.run_recaps(AFTER+timedelta(minutes=1))
        self.send.assert_not_called()
        self.assertEqual(self.fetch.call_count, 2) # once per town, no recheck
        prefs.atomic_json(self.path, {})
        self.rows = [dict(ARVADA, frequency_changed_at=AFTER.isoformat())]
        self.fetch.reset_mock()
        self.run_recaps(AFTER+timedelta(minutes=1))
        self.fetch.assert_not_called()

    def test_date_only_and_offset_aware_reports(self):
        zone = daily.subscriber_zone(self.rows)
        start = CUTOFF-timedelta(hours=24)
        self.assertEqual(daily.observation_window_match(obs("S1","2026-12-21 16:59"), zone, start, CUTOFF),(True,False))
        self.assertEqual(daily.observation_window_match(obs("S1","2026-12-20"), zone, start, CUTOFF),(True,True))
        self.assertEqual(daily.observation_window_match(obs("S1","2026-12-19"), zone, start, CUTOFF),(False,True))
        self.assertEqual(daily.observation_window_match(obs("S1","2026-12-21", observed_at="2026-12-21T18:00:00-05:00"), zone, start,CUTOFF),(True,False))

    def test_date_only_not_emailed_twice(self):
        self.fetch.return_value = [obs("S1", "2026-12-21")]
        self.run_recaps(AFTER)
        self.run_recaps(AFTER+timedelta(days=1))
        self.send.assert_called_once()

    def test_one_map_and_multiple_numbered_public_pins(self):
        points = ((1,39.8,-105.1),(2,40,-105.3))
        img = io.BytesIO()
        Image.new("RGB", (alert_maps.WIDTH,alert_maps.HEIGHT),"white").save(img,"PNG")
        resp = MagicMock()
        resp.__enter__.return_value.read.return_value = img.getvalue()
        alert_maps.recap_map_png.cache_clear()
        with patch("alert_maps.urllib.request.urlopen", return_value=resp):
            png = alert_maps.recap_map_png(points)
        rendered = Image.open(io.BytesIO(png))
        _, pixels = alert_maps._recap_map_geometry(points)
        for _,x,y in pixels:
            colors = [rendered.getpixel((int(x*2)+dx,int(y*2)+dy)) for dx in range(-20,21) for dy in range(-20,21)]
            self.assertIn((181,80,42),colors)
        entries = [{"obs":obs("S1","2026-12-21 16:00"),"towns":["Arvada"]},
                   {"obs":obs("S2","2026-12-21 15:00",lat=40,lng=-105.3),"towns":["Boulder"]},
                   {"obs":obs("S3","2026-12-21 14:00",lat=None,lng=None),"towns":["Arvada"]}]
        with patch.object(alert,"hosted_recap_map_url",return_value="https://turkeyalert.com/alert-maps/example.png") as image:
            payload=alert.build_recap_payload(EMAIL,"sender@example.com","https://turkeyalert.com",entries)
        self.assertEqual(payload["html"].count("<img "),1)
        self.assertEqual(image.call_args.args[1],list(points))
        self.assertIn("3 turkey sightings",payload["subject"])
        self.assertIn("last 24 hours",payload["text"])
        self.assertNotIn("attachments",payload)

    def test_one_time_operator_opt_in_does_not_override_later_choice(self):
        with tempfile.TemporaryDirectory() as temp:
            file=str(Path(temp)/"subscribers.json")
            prefs.atomic_json(file,[dict(ARVADA,frequency="instant"),dict(BOULDER,frequency="instant"),
                                    dict(BOULDER,email="other@example.com",frequency="instant")])
            with patch.object(server,"SUBSCRIBERS_FILE",file), patch.dict(os.environ,{"DAILY_RECAP_OPT_IN_EMAIL":EMAIL}):
                server.apply_recap_opt_in()
                rows=server.load_subscribers()
                self.assertEqual(prefs.frequency_for(rows,EMAIL),"daily")
                self.assertEqual(prefs.frequency_for(rows,"other@example.com"),"instant")
                for row in rows:
                    if row["email"] == EMAIL: row["frequency"]="instant"
                server.save_subscribers(rows)
                server.apply_recap_opt_in()
                self.assertEqual(prefs.frequency_for(server.load_subscribers(),EMAIL),"instant")

    def test_operator_list_opt_in_applies_once_without_env(self):
        self.assertIn("chloeesps@proton.me", server.OPERATOR_DAILY_RECAP_EMAILS)
        with tempfile.TemporaryDirectory() as temp:
            file=str(Path(temp)/"subscribers.json")
            prefs.atomic_json(file,[dict(ARVADA,frequency="instant"),
                                    dict(BOULDER,email="other@example.com",frequency="instant")])
            env={k:v for k,v in os.environ.items() if k != "DAILY_RECAP_OPT_IN_EMAIL"}
            with patch.object(server,"SUBSCRIBERS_FILE",file), \
                 patch.object(server,"OPERATOR_DAILY_RECAP_EMAILS",{EMAIL}), \
                 patch.dict(os.environ,env,clear=True):
                server.apply_recap_opt_in()
                rows=server.load_subscribers()
                self.assertEqual(prefs.frequency_for(rows,EMAIL),"daily")
                self.assertEqual(prefs.frequency_for(rows,"other@example.com"),"instant")
                for row in rows:
                    if row["email"] == EMAIL: row["frequency"]="instant"
                server.save_subscribers(rows)
                server.apply_recap_opt_in()
                self.assertEqual(prefs.frequency_for(server.load_subscribers(),EMAIL),"instant")


if __name__ == "__main__":
    unittest.main()
