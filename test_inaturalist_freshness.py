"""Freshness filter for iNaturalist sightings.

Regression test for Dec 28, 2026: a wild turkey observed Aug 10 was
emailed as a new sighting near Roswell because the poller filtered on
the iNaturalist created date only, with no observed-date cutoff.
"""
import io
import json
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import turkey_alert as alert


def record(rid, observed_days_ago, **extra):
    day = (datetime.now(timezone.utc) - timedelta(days=observed_days_ago)).date()
    return {
        "id": rid,
        "observed_on": day.isoformat(),
        "time_observed_at": f"{day.isoformat()}T09:30:00-05:00",
        "place_guess": "Bald Ridge Rd, Cumming, GA",
        "uri": f"https://www.inaturalist.org/observations/{rid}",
        **extra,
    }


class InaturalistFreshnessTests(unittest.TestCase):
    def fetch(self, records, **kwargs):
        payload = json.dumps({"results": records}).encode()
        captured = {}

        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            return io.BytesIO(payload)

        with patch.object(alert.urllib.request, "urlopen", fake_urlopen):
            out = alert.fetch_inaturalist(34.0232, -84.3616, 40, **kwargs)
        return out, captured["url"]

    def test_fresh_sighting_alerts(self):
        out, _ = self.fetch([record(1, 0), record(2, 2)])
        self.assertEqual([o["subId"] for o in out], ["inat-1", "inat-2"])

    def test_stale_observation_does_not_alert(self):
        # The Aug 10 observation that went out Dec 28 was about 140 days old.
        out, _ = self.fetch([record(3, 140)])
        self.assertEqual(out, [])

    def test_boundary_date_is_included_day_before_is_not(self):
        out, _ = self.fetch([record(4, alert.BACK_DAYS),
                             record(5, alert.BACK_DAYS + 1)])
        self.assertEqual([o["subId"] for o in out], ["inat-4"])

    def test_undated_record_does_not_alert(self):
        out, _ = self.fetch([{"id": 6, "place_guess": "Somewhere"}])
        self.assertEqual(out, [])

    def test_query_filters_on_observed_and_created_dates(self):
        _, url = self.fetch([record(7, 0)])
        params = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        since = (datetime.now(timezone.utc)
                 - timedelta(days=alert.BACK_DAYS)).strftime("%Y-%m-%d")
        self.assertEqual(params["d1"], [since])
        self.assertEqual(params["created_d1"], [since])

    def test_coyote_path_uses_same_filter(self):
        out, url = self.fetch([record(8, 90), record(9, 1)],
                              taxon="Canis latrans", species="coyote")
        self.assertEqual([o["subId"] for o in out], ["inat-9"])
        self.assertEqual(out[0]["species"], "coyote")

    def test_wider_window_for_report_volume(self):
        # Radius density checks ask for 90 days; a 30-day-old observation
        # counts there even though it would never alert.
        out, _ = self.fetch([record(10, 30)], days=90)
        self.assertEqual([o["subId"] for o in out], ["inat-10"])


if __name__ == "__main__":
    unittest.main()
