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
    # A wider view reduces topographic detail and gives nearby towns context.
    half_width = 15500 / math.cos(math.radians(lat))
    half_height = half_width * HEIGHT / WIDTH
    bbox = ",".join(str(round(v, 3)) for v in (
        x - half_width, y - half_height, x + half_width, y + half_height))
    return MAP_URL + "?" + urllib.parse.urlencode({
        "bbox": bbox, "bboxSR": 3857, "imageSR": 3857,
        "size": f"{WIDTH},{HEIGHT}", "format": "png24", "f": "image",
    })


def _style_map(img):
    """Muted, warm street-map palette with the geographic content preserved."""
    from PIL import Image, ImageEnhance, ImageOps
    original = img.convert("RGB")
    gray = ImageOps.grayscale(original)
    neutral = ImageOps.colorize(gray, black="#495550", white="#f9f9f5")
    # Keep subdued hints of the original parks, rivers and road colors.
    pastel = ImageEnhance.Color(original).enhance(0.60)
    pastel = Image.blend(pastel, Image.new("RGB", original.size, "#f9f9f5"), 0.20)
    return Image.blend(neutral, pastel, 0.34)


def _decorate_map(img):
    """Antialiased sighting marker, a single label, and unobtrusive attribution."""
    from PIL import Image, ImageDraw, ImageFont
    cx, cy = WIDTH // 2, HEIGHT // 2
    scale = 3
    overlay = Image.new("RGBA", (WIDTH * scale, HEIGHT * scale), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    def rect(x1, y1, x2, y2):
        return tuple(round(v * scale) for v in (x1, y1, x2, y2))

    def poly(points):
        return [(round(x * scale), round(y * scale)) for x, y in points]

    # A white-backed rust pin with a softly transparent ground halo. The tip
    # stays at the center of the map, exactly at the reported coordinates.
    rust = "#943e2e"
    draw.ellipse(rect(cx-25, cy-12, cx+25, cy+12), fill=(148, 62, 46, 35))
    draw.ellipse(rect(cx-13, cy-5, cx+13, cy+5), fill=(80, 48, 35, 32))
    draw.polygon(poly([(cx-18,cy-24),(cx+18,cy-24),(cx,cy+1)]), fill="white")
    draw.ellipse(rect(cx-22,cy-50,cx+22,cy-6), fill="white")
    draw.polygon(poly([(cx-14,cy-24),(cx+14,cy-24),(cx,cy-3)]), fill=rust)
    draw.ellipse(rect(cx-18,cy-46,cx+18,cy-10), fill=rust)
    draw.ellipse(rect(cx-6,cy-34,cx+6,cy-22), fill="white")

    font = ImageFont.load_default(size=23*scale)
    label = "Spotted here"
    tw = draw.textlength(label, font=font) / scale
    pill_w = tw + 34
    y = cy - 102
    draw.rounded_rectangle(rect(cx-pill_w/2, y+3, cx+pill_w/2, y+43),
                           radius=12*scale, fill=(45, 40, 35, 32))
    draw.rounded_rectangle(rect(cx-pill_w/2, y, cx+pill_w/2, y+40),
                           radius=12*scale, fill="white", outline="#e1e3df", width=scale)
    draw.text((cx*scale, (y+20)*scale), label, font=font, fill="#42352f", anchor="mm")

    credit_font = ImageFont.load_default(size=14*scale)
    credit = "Map: USGS The National Map"
    cw = draw.textlength(credit, font=credit_font) / scale
    draw.rounded_rectangle(rect(8, HEIGHT-30, cw+24, HEIGHT-7), radius=5*scale,
                           fill=(255,255,255,230))
    draw.text((16*scale, (HEIGHT-18.5)*scale), credit, font=credit_font,
              fill="#56615b", anchor="lm")
    overlay = overlay.resize(img.size, Image.Resampling.LANCZOS)
    return Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")


@lru_cache(maxsize=32)
def map_attachment(lat, lng):
    """Render once per sighting per polling run, not once per recipient.

    Any map outage or missing optional local dependency must not stop alerts.
    """
    try:
        from PIL import Image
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
        img = _decorate_map(_style_map(img))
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
