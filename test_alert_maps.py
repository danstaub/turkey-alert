import tempfile
import urllib.parse
import io
import unittest
from unittest.mock import MagicMock, patch

from PIL import Image
import alert_maps
import turkey_alert


class MapTests(unittest.TestCase):
    def setUp(self):
        alert_maps.map_png.cache_clear()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = patch.dict('os.environ', {'ALERT_MAP_DIR': directory.name})
        env.start()
        self.addCleanup(env.stop)
        self.obs = {"subId": "S123", "locName": "Public park", "obsDt": "2026-12-20 12:00",
                    "lat": 35.22, "lng": -80.84, "howMany": 2, "source": "ebird"}

    def payload(self, obs):
        return turkey_alert.build_email_payload(
            "test@example.com", "sender@example.com", "https://turkeyalert.com", obs, "Charlotte, NC")

    def test_hosted_map_and_cache(self):
        image = io.BytesIO()
        Image.new("RGB", (720, 420), "white").save(image, "PNG")
        response = MagicMock()
        response.__enter__.return_value.read.return_value = image.getvalue()
        with patch("alert_maps.urllib.request.urlopen", return_value=response) as fetch:
            p = self.payload(self.obs)
            self.payload(self.obs)
            self.assertEqual(fetch.call_count, 1)
        self.assertNotIn("attachments", p)
        self.assertNotIn("cid:", p["html"])
        import re
        url = re.search(r'<img src="([^"]+)"', p["html"]).group(1)
        self.assertTrue(url.startswith("https://turkeyalert.com/alert-maps/"))
        name = urllib.parse.urlparse(url).path.rsplit("/", 1)[-1]
        png = alert_maps.read_hosted_map(name)
        self.assertIsNotNone(png)
        self.assertIsNone(alert_maps.read_hosted_map("../subscribers.json"))
        self.assertNotIn("google.com/maps", p["text"])
        self.assertNotIn("google.com/maps", p["html"])
        self.assertIn("Map of reported location", p["html"])
        self.assertEqual(p["html"].count("Open on eBird"), 1)
        self.assertIn("unsubscribe", p["html"])
        self.assertIn("ebird.org/checklist/S123", p["html"])
        with Image.open(io.BytesIO(png)) as img:
            self.assertEqual(img.size, (420, 420))
            # The map is now square and centered on the actual observation.
            self.assertTrue(all(abs(a-b) <= 4 for a,b in zip(img.getpixel((222, 210)), (181, 80, 42))))
            self.assertTrue(all(abs(a-b) <= 4 for a,b in zip(img.getpixel((210, 210)), (255, 253, 248))))

    def test_personalized_preview_card(self):
        image = io.BytesIO()
        Image.new("RGB", (720, 420), "white").save(image, "PNG")
        response = MagicMock()
        response.__enter__.return_value.read.return_value = image.getvalue()
        with patch("sketch_map.render_sketch", side_effect=OSError("offline")), patch("alert_maps.urllib.request.urlopen", return_value=response):
            p = turkey_alert.build_email_payload("test@example.com", "sender@example.com",
                "https://turkeyalert.com", self.obs, "Charlotte, NC", preview_card=True)
            q = turkey_alert.build_email_payload("test@example.com", "sender@example.com",
                "https://turkeyalert.com", dict(self.obs, howMany=3), "Charlotte, NC", preview_card=True)
        import re
        get_url = lambda payload: re.search(r'<img src="([^"]+)"', payload["html"]).group(1)
        self.assertEqual(get_url(p), get_url(q))  # Same location, same map-only graphic.
        self.assertNotIn("attachments", p)
        self.assertIn("2 Wild turkeys near Charlotte, NC", p["text"])
        self.assertIn("3 Wild turkeys near Charlotte, NC", q["text"])
        self.assertIn("Seen Dec 20 at 12:00 PM", p["html"])
        self.assertIn("Public park", p["html"])
        self.assertNotIn("Open map", p["html"])
        self.assertNotIn("What to do now", p["html"])

    def test_sketch_real_geometry_projection(self):
        from sketch_map import render_features, W, H, ROAD
        features = [{"type":"way", "tags":{"highway":"primary","name":"Main Road"},
                     "geometry":[{"lat":35.22,"lon":-80.87},{"lat":35.22,"lon":-80.81}]}]
        img = render_features(35.22,-80.84,features)
        self.assertEqual(img.size,(W,H))
        self.assertEqual(img.getpixel((W//2,H//2)),(229,199,154))
        with patch.dict("os.environ", {"SKETCH_MAP_PREVIEW": "1"}), patch("sketch_map.render_sketch", return_value=img):
            p = turkey_alert.build_email_payload("test@example.com","sender@example.com",
                "https://turkeyalert.com",self.obs,"Charlotte, NC",preview_card=True)
        self.assertIn("alert-maps/",p["html"])
        self.assertNotIn("attachments",p)

    def test_light_palette_preserves_map_contrast(self):
        img = Image.new("RGB", (720, 420), "white")
        from PIL import ImageDraw
        draw = ImageDraw.Draw(img)
        draw.rectangle((15, 15, 45, 45), fill="black")
        draw.rectangle((60, 15, 90, 45), fill=(50, 160, 220))
        styled = alert_maps._style_map(img)
        background = styled.getpixel((10, 10))
        road = styled.getpixel((30, 30))
        water = styled.getpixel((75, 30))
        self.assertGreater(min(background), 230)
        self.assertLess(sum(road), sum(background))
        self.assertGreater(water[2], water[0])
        self.assertEqual(alert_maps._decorate_map(styled).size, (720, 420))

    def test_map_outage_keeps_link_and_alert(self):
        with patch("alert_maps.urllib.request.urlopen", side_effect=OSError("offline")):
            p = self.payload(self.obs)
        self.assertNotIn("attachments", p)
        self.assertNotIn("Open map", p["html"])
        self.assertIn("Open on eBird", p["html"])
        self.assertIn("Open on eBird", p["html"])

    def test_storage_failure_keeps_link_and_alert(self):
        with patch("alert_maps.map_png", return_value=b"png"), patch("alert_maps.os.makedirs", side_effect=OSError("disk full")):
            p = self.payload(self.obs)
        self.assertNotIn("attachments", p)
        self.assertNotIn("<img", p["html"])
        self.assertNotIn("Open map", p["html"])
        self.assertIn("Open on eBird", p["html"])

    def test_private_or_missing_coordinates(self):
        for record in ({"obscured": True, "location": "35,-80"},
                       {"geoprivacy": "private", "location": "35,-80"},
                       {"taxon_geoprivacy": "obscured", "location": "35,-80"}, {}):
            self.assertEqual(alert_maps.inat_public_coordinates(record), {})
        obs = dict(self.obs, lat=None, lng=None, source="inaturalist",
                   url="https://www.inaturalist.org/observations/123")
        with patch("alert_maps.urllib.request.urlopen") as fetch:
            p = self.payload(obs)
        fetch.assert_not_called()
        self.assertNotIn("attachments", p)
        self.assertNotIn("google.com/maps", p["html"])
        self.assertIn("Open on iNaturalist", p["html"])
        self.assertNotIn("Open on eBird", p["html"])

    def test_sighting_card_human_readable_address_and_single_action(self):
        obs = dict(self.obs, locName="US-GA-Marietta-2397 Westport Cir SW - 33.9127x-84.6228",
                   howMany=7, lat=33.9127, lng=-84.6228)
        with patch("turkey_alert.hosted_map_url", return_value="https://turkeyalert.com/alert-maps/example.png"):
            payload = self.payload(obs)
        self.assertIn("2397 Westport Cir SW", payload["html"])
        self.assertIn("Marietta, GA", payload["html"])
        self.assertIn("33.9127, -84.6228", payload["html"])
        self.assertNotIn("US-GA-Marietta-", payload["html"])
        self.assertEqual(payload["html"].count("Open on eBird"), 1)
        self.assertNotIn("View sighting on map", payload["html"])
        self.assertNotIn("google.com/maps", payload["text"])
        self.assertIn("#304b39", payload["html"])
        self.assertIn("@media only screen", payload["html"])
        self.assertIn("Have a turkey story?", payload["html"])

    def test_sighting_card_unknown_count_without_coordinates(self):
        payload = self.payload(dict(self.obs, howMany=None, lat=None, lng=None))
        self.assertIn("Count not reported", payload["html"])
        self.assertNotIn("<img", payload["html"])
        self.assertIn("Open on eBird", payload["html"])
        self.assertIn("Public park", payload["html"])

    def test_public_inaturalist_point(self):
        record = {"geojson": {"type": "Point", "coordinates": [-80.84, 35.22]}}
        self.assertEqual(alert_maps.inat_public_coordinates(record), {"lat": 35.22, "lng": -80.84})
        self.assertIsNone(alert_maps.valid_coordinates(float("nan"), -80))
        self.assertIsNone(alert_maps.valid_coordinates(100, -80))


if __name__ == "__main__":
    unittest.main()
