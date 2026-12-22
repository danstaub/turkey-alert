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
        self.assertIn("google.com/maps/search/", p["text"])
        self.assertIn("USGS The National Map", p["html"])
        self.assertIn("unsubscribe", p["html"])
        self.assertIn("ebird.org/checklist/S123", p["html"])
        with Image.open(io.BytesIO(png)) as img:
            self.assertEqual(img.size, (720, 420))
            # Sample the rust ring, away from the white center and edges.
            self.assertEqual(img.getpixel((503, 210)), (181, 80, 42))
            self.assertEqual(img.getpixel((270, 100)), (250, 246, 239))
            self.assertEqual(img.getpixel((110, 363)), (40, 34, 32))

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
        self.assertNotEqual(get_url(p), get_url(q))
        self.assertNotIn("attachments", p)
        self.assertIn("2 Wild Turkeys near Charlotte, NC. Seen Dec 20 at 12:00 PM at Public park", p["html"])
        self.assertIn("What to do now", p["html"])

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
        self.assertIn("View sighting on map", p["html"])
        self.assertIn("View on eBird", p["html"])

    def test_storage_failure_keeps_link_and_alert(self):
        with patch("alert_maps.map_png", return_value=b"png"), patch("alert_maps.os.makedirs", side_effect=OSError("disk full")):
            p = self.payload(self.obs)
        self.assertNotIn("attachments", p)
        self.assertNotIn("<img", p["html"])
        self.assertIn("View sighting on map", p["html"])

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
        self.assertIn("View on iNaturalist", p["html"])

    def test_public_inaturalist_point(self):
        record = {"geojson": {"type": "Point", "coordinates": [-80.84, 35.22]}}
        self.assertEqual(alert_maps.inat_public_coordinates(record), {"lat": 35.22, "lng": -80.84})
        self.assertIsNone(alert_maps.valid_coordinates(float("nan"), -80))
        self.assertIsNone(alert_maps.valid_coordinates(100, -80))


if __name__ == "__main__":
    unittest.main()
