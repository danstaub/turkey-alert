"""Near-duplicate suppression: same flock, two checklists, one alert."""
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta

import turkey_alert as ta

TOWN = "34.0232,-84.3616"
# Dec 30, 2026 Roswell pair that prompted this: 5 turkeys, 1 minute
# and about a mile apart, separate eBird checklists.
FIRST = {"subId": "S1", "howMany": 5, "obsDt": "2026-12-30 15:07",
         "lat": 34.15244, "lng": -84.74762, "locName": "I-75 S, Emerson"}
SECOND = {"subId": "S2", "howMany": 5, "obsDt": "2026-12-30 15:08",
          "lat": 34.13786, "lng": -84.73736, "locName": "I-75 S, Emerson"}


def anchor(obs, town=TOWN):
    return ta._alert_anchor(town, obs)


class NearDuplicateTests(unittest.TestCase):
    def test_roswell_pair_suppressed(self):
        self.assertTrue(ta.is_near_duplicate(TOWN, SECOND, [anchor(FIRST)]))

    def test_different_count_alerts(self):
        obs = dict(SECOND, howMany=6)
        self.assertFalse(ta.is_near_duplicate(TOWN, obs, [anchor(FIRST)]))

    def test_different_species_alerts(self):
        obs = dict(SECOND, species="coyote")
        self.assertFalse(ta.is_near_duplicate(TOWN, obs, [anchor(FIRST)]))

    def test_other_town_alerts(self):
        # Same flock can be near two towns; each town gets its alert.
        self.assertFalse(ta.is_near_duplicate("35.2271,-80.8431", SECOND, [anchor(FIRST)]))

    def test_over_30_minutes_alerts(self):
        obs = dict(SECOND, obsDt="2026-12-30 15:38")
        self.assertFalse(ta.is_near_duplicate(TOWN, obs, [anchor(FIRST)]))
        obs = dict(SECOND, obsDt="2026-12-30 15:37")
        self.assertTrue(ta.is_near_duplicate(TOWN, obs, [anchor(FIRST)]))

    def test_over_2_miles_alerts(self):
        obs = dict(SECOND, lat=34.20, lng=-84.74762)  # ~3.3 miles north
        self.assertFalse(ta.is_near_duplicate(TOWN, obs, [anchor(FIRST)]))

    def test_missing_count_never_suppressed(self):
        # iNaturalist sightings carry no count.
        obs = dict(SECOND, howMany=None)
        self.assertFalse(ta.is_near_duplicate(TOWN, obs, [anchor(FIRST)]))
        obs = dict(SECOND)
        self.assertFalse(ta.is_near_duplicate(TOWN, obs, [anchor(dict(FIRST, howMany=None))]))

    def test_missing_coords_or_time_never_suppressed(self):
        self.assertFalse(ta.is_near_duplicate(TOWN, dict(SECOND, lat=None), [anchor(FIRST)]))
        self.assertFalse(ta.is_near_duplicate(TOWN, dict(SECOND, obsDt="2026-12-30"), [anchor(FIRST)]))

    def test_same_checklist_not_near_duplicate(self):
        # Exact dedupe is the seen set's job, not this check.
        self.assertFalse(ta.is_near_duplicate(TOWN, FIRST, [anchor(FIRST)]))

    def test_prune_drops_old_anchors(self):
        now = datetime(2026, 12, 30, 16, 0)
        old = anchor(dict(FIRST, obsDt="2026-12-27 15:07"))
        fresh = anchor(SECOND)
        self.assertEqual(ta._prune_recent_alerts([old, fresh], now=now), [fresh])

    def test_recent_alerts_persist_in_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_state = ta.STATE_FILE
            ta.STATE_FILE = os.path.join(tmp, "seen.json")
            try:
                fresh = dict(FIRST, obsDt=datetime.now().strftime("%Y-%m-%d %H:%M"))
                ta.save_state({"a"}, {"b"}, [anchor(fresh)])
                self.assertEqual(ta.load_recent_alerts()[0]["subId"], "S1")
                # A later save without recent_alerts preserves them
                # (signup seeding writes state this way).
                ta.save_state({"a", "c"}, {"b"})
                self.assertEqual(ta.load_recent_alerts()[0]["subId"], "S1")
                with open(ta.STATE_FILE) as f:
                    data = json.load(f)
                self.assertEqual(data["seen"], ["a", "c"])
            finally:
                ta.STATE_FILE = old_state


if __name__ == "__main__":
    unittest.main()
