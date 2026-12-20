"""Static, pinned alert maps from the public-domain USGS National Map."""
import base64
import io
import math
import sys
import urllib.parse
import urllib.request
from functools import lru_cache

MAP_URL = "https://basemap.nationalmap.gov/arcgis/rest/services/USGSTopo/MapServer/export"
WIDTH, HEIGHT = 720, 420
CID = "turkey-sighting-map"


def valid_coordinates(lat, lng):
    try:
        if isinstance(lat, bool) or isinstance(lng, bool):
            return None
        lat, lng = float(lat), float(lng)
        if math.isfinite(lat) and math.isfinite(lng) and -85 <= lat <= 85 and -180 <= lng <= 180:
            return round(lat, 5), round(lng, 5)
    except (ValueError, TypeError):
        pass
    return None


def inat_public_coordinates(record):
    """Never pin a randomized or hidden iNaturalist observation."""
    if record.get("obscured") or any(
        record.get(key) in ("obscured", "private")
        for key in ("geoprivacy", "taxon_geoprivacy")
    ):
        return {}
    geo = record.get("geojson") or {}
    coords = geo.get("coordinates") or []
    if geo.get("type") == "Point" and len(coords) >= 2:
        point = valid_coordinates(coords[1], coords[0])
    else:
        location = record.get("location") or ""
        parts = location.split(",") if isinstance(location, str) else []
        point = valid_coordinates(*parts) if len(parts) == 2 else None
    return {"lat": point[0], "lng": point[1]} if point else {}


def directions_url(lat, lng):
    return "https://www.google.com/maps/search/?" + urllib.parse.urlencode({
        "api": 1, "query": f"{lat},{lng}",
    })


def _map_request_url(lat, lng):
    # Center on the reported location in Web Mercator; maintain the image's
    # aspect ratio so the center of the returned map is the observation.
    radius = 6378137
    x = radius * math.radians(lng)
    y = radius * math.asinh(math.tan(math.radians(lat)))
    half_width = 12000 / math.cos(math.radians(lat))
    half_height = half_width * HEIGHT / WIDTH
    bbox = ",".join(str(round(v, 3)) for v in (
        x - half_width, y - half_height, x + half_width, y + half_height))
    return MAP_URL + "?" + urllib.parse.urlencode({
        "bbox": bbox, "bboxSR": 3857, "imageSR": 3857,
        "size": f"{WIDTH},{HEIGHT}", "format": "png24", "f": "image",
    })


@lru_cache(maxsize=32)
def map_attachment(lat, lng):
    """Render once per sighting per polling run, not once per recipient.

    Any map outage or missing optional local dependency must not stop alerts.
    """
    try:
        from PIL import Image, ImageDraw, ImageFont
        req = urllib.request.Request(_map_request_url(lat, lng), headers={
            "User-Agent": "TurkeyAlert/1.0 (+https://turkeyalert.com)",
            "Accept": "image/png",
        })
        with urllib.request.urlopen(req, timeout=8) as resp:
            raw = resp.read(2_000_001)
        if len(raw) > 2_000_000 or not raw.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("Unexpected map image response")
        with Image.open(io.BytesIO(raw)) as original:
            if original.size != (WIDTH, HEIGHT):
                raise ValueError("Unexpected map image dimensions")
            img = original.convert("RGB")
        draw = ImageDraw.Draw(img)
        cx, cy = WIDTH // 2, HEIGHT // 2
        # The tip of the rust-red pin is the actual reported point.
        draw.polygon([(cx-15,cy-21),(cx+15,cy-21),(cx,cy)], fill="#9e392a", outline="white", width=2)
        draw.ellipse((cx-18,cy-43,cx+18,cy-7), fill="#9e392a", outline="white", width=3)
        draw.ellipse((cx-5,cy-30,cx+5,cy-20), fill="white")
        font = ImageFont.load_default(size=14)
        label = "Map: USGS The National Map"
        box = draw.textbbox((0,0), label, font=font)
        tw = box[2] - box[0]
        draw.rectangle((WIDTH-tw-18, HEIGHT-25, WIDTH, HEIGHT), fill="white")
        draw.text((WIDTH-tw-9, HEIGHT-22), label, fill="#333333", font=font)
        out = io.BytesIO()
        img.save(out, format="PNG", optimize=True)
        return {
            "filename": "turkey-sighting-map.png",
            "content_type": "image/png",
            "content_id": CID,
            "content": base64.b64encode(out.getvalue()).decode("ascii"),
        }
    except Exception as exc:
        print(f"Alert map unavailable: {type(exc).__name__}: {exc}", file=sys.stderr)
        return None
