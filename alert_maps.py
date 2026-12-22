"""Static, pinned alert maps from the public-domain USGS National Map."""
import hashlib
import os
import re
import tempfile
import io
import math
import sys
import urllib.parse
import urllib.request
from functools import lru_cache

MAP_URL = "https://basemap.nationalmap.gov/arcgis/rest/services/USGSTopo/MapServer/export"
WIDTH, HEIGHT = 720, 420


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
    # The centered map panel crops the sides of this image. At this
    # scale its visible width is roughly 14 km, with local context.
    half_width = 12500 / math.cos(math.radians(lat))
    half_height = half_width * HEIGHT / WIDTH
    bbox = ",".join(str(round(v, 3)) for v in (
        x - half_width, y - half_height, x + half_width, y + half_height))
    return MAP_URL + "?" + urllib.parse.urlencode({
        "bbox": bbox, "bboxSR": 3857, "imageSR": 3857,
        "size": f"{WIDTH},{HEIGHT}", "format": "png24", "f": "image",
    })


# The email artwork is a branded field card, not a raw map screenshot.
MAP_PANEL = (280, 16, 704, 404)
PAPER = "#faf6ef"
INK = "#282220"
RUST = "#b5502a"
BORDER = "#e8ddd0"


def _style_map(img):
    """Turn the real map into a quiet, pale cartographic backdrop."""
    from PIL import Image, ImageEnhance, ImageFilter, ImageOps
    rgb = img.convert("RGB")
    # Suppress very fine clutter, while keeping the actual geography and
    # major roads. This is a raster treatment, not a new or invented map.
    soft = rgb.filter(ImageFilter.GaussianBlur(0.6))
    gray = ImageOps.grayscale(soft)
    neutral = ImageOps.colorize(gray, black="#a6aa9e", white="#f3f1e8")
    tinted = ImageEnhance.Color(soft).enhance(0.70)
    tinted = Image.blend(tinted, Image.new("RGB", rgb.size, "#f3f1e8"), 0.64)
    return Image.blend(neutral, tinted, 0.32)


def _decorate_map(img, sighting=None, credit="USGS The National Map"):
    """Compose a self-contained Turkey Alert field card around the real map."""
    from PIL import Image, ImageDraw, ImageFont, ImageOps
    scale = 3
    size = (WIDTH * scale, HEIGHT * scale)
    canvas = Image.new("RGB", size, "#ffffff")
    draw = ImageDraw.Draw(canvas)
    x1, y1, x2, y2 = MAP_PANEL
    pw, ph = x2-x1, y2-y1
    cx, cy = (x1+x2)/2, (y1+y2)/2

    def rect(x1, y1, x2, y2):
        return tuple(round(v*scale) for v in (x1,y1,x2,y2))

    def font(px):
        return ImageFont.load_default(size=px*scale)

    def txt(x, y, s, px, color=INK, anchor="lt", heavy=False):
        draw.text((round(x*scale), round(y*scale)), s, font=font(px),
                  fill=color, anchor=anchor,
                  stroke_width=1 if heavy else 0, stroke_fill=color)

    # A warm rounded card, with a separate inset map. The crop is symmetric
    # about the map center, so the marker still represents the actual point.
    draw.rounded_rectangle(rect(1,1,719,419), radius=22*scale,
                           fill=PAPER, outline=BORDER, width=2*scale)
    panel_size = (pw*scale, ph*scale)
    panel = ImageOps.fit(img, panel_size, method=Image.Resampling.LANCZOS,
                         centering=(0.5,0.5))
    mask = Image.new("L", panel_size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0,0,panel_size[0]-1,panel_size[1]-1),
                                         radius=14*scale, fill=255)
    canvas.paste(panel, (x1*scale,y1*scale), mask)
    draw.rounded_rectangle(rect(x1,y1,x2-1,y2-1), radius=14*scale,
                           outline="#dedbcf", width=scale)

    # Small field-guide masthead and a generous typographic hierarchy.
    txt(25, 33, "TURKEY ALERT", 19, "#8a5a2b", heavy=True)
    draw.line(rect(25,66,253,66), fill=BORDER, width=scale)
    if sighting is None:
        txt(25, 105, "Spotted", 49, INK, heavy=True)
        txt(25, 160, "here.", 49, INK, heavy=True)
        txt(27, 231, "Reported location", 20, "#6b6560")
    else:
        count, town, date = sighting[:3]
        place = sighting[3] if len(sighting) > 3 else ""

        def fit_text(x, y, value, px, color=INK, heavy=False, min_px=15):
            value = str(value)
            while px > min_px and draw.textlength(value, font=font(px)) > 225*scale:
                px -= 1
            while len(value) > 1 and draw.textlength(value, font=font(px)) > 225*scale:
                value = value[:-2].rstrip() + "…"
            txt(x, y, value, px, color, heavy=heavy)
            return px

        def wrap_text(x, y, value, px, color, max_lines=3, line_h=24):
            words, lines, cur = str(value).split(), [], ""
            for w in words:
                trial = (cur + " " + w).strip()
                if cur and draw.textlength(trial, font=font(px)) > 225*scale:
                    lines.append(cur); cur = w
                    if len(lines) == max_lines: break
                else:
                    cur = trial
            if cur and len(lines) < max_lines: lines.append(cur)
            if lines and len(" ".join(lines)) < len(str(value)):
                lines[-1] = lines[-1].rstrip("…") + "…"
            for i, line in enumerate(lines):
                txt(x, y + i*line_h, line, px, color)
            return y + len(lines)*line_h

        headline = (f"{count} Wild Turkey" if count == "1" else
                    f"{count} Wild Turkeys" if count else "Wild Turkeys")
        y = wrap_text(25, 82, headline, 34, INK, max_lines=2, line_h=40)
        # heavy pass for headline weight
        y += 6
        fit_text(25, y, f"near {town}", 24, "#8a5a2b", True); y += 38
        fit_text(27, y, date, 21, "#6b6560"); y += 32
        if place:
            wrap_text(27, y, place, 18, "#6b6560", max_lines=3, line_h=23)

    # A clean map affordance; the entire image is clickable in the email.
    draw.rounded_rectangle(rect(25,320,249,373), radius=26*scale, fill=INK)
    txt(44, 346, "Open map", 23, "#fffdf8", anchor="lm", heavy=True)
    draw.line(rect(218,352,230,340), fill="#fffdf8", width=2*scale)
    draw.line(rect(220,340,230,340), fill="#fffdf8", width=2*scale)
    draw.line(rect(230,340,230,350), fill="#fffdf8", width=2*scale)

    # Custom target marker instead of a stock map pin. The central dot is
    # exactly the publicly reported location; the surrounding ring is
    # decorative and does not represent an uncertainty or search radius.
    overlay = Image.new("RGBA", size, (0,0,0,0))
    od = ImageDraw.Draw(overlay)
    if credit.startswith("© OpenStreetMap"):
        od.ellipse(rect(cx-20,cy-20,cx+20,cy+20), fill=(181,80,42,24),
                   outline=(181,80,42,100), width=scale)
        od.ellipse(rect(cx-12,cy-12,cx+12,cy+12), fill="#ffffff")
        od.ellipse(rect(cx-9,cy-9,cx+9,cy+9), fill=RUST)
    else:
        od.ellipse(rect(cx-39,cy-39,cx+39,cy+39), fill=(181,80,42,24),
                   outline=(181,80,42,95), width=2*scale)
        od.ellipse(rect(cx-25,cy-25,cx+25,cy+25), fill=(40,34,32,32))
        od.ellipse(rect(cx-23,cy-23,cx+23,cy+23), fill="#ffffff")
        od.ellipse(rect(cx-18,cy-18,cx+18,cy+18), fill=RUST)
        od.ellipse(rect(cx-5,cy-5,cx+5,cy+5), fill="#fffdf8")
    canvas = Image.alpha_composite(canvas.convert("RGBA"),overlay).convert("RGB")
    draw = ImageDraw.Draw(canvas)

    # Keep the source visible without a large credit overlay on the map.
    cf = font(13)
    tw = draw.textlength(credit,font=cf)/scale
    draw.rounded_rectangle(rect(x2-tw-22,y2-26,x2-7,y2-7),
                           radius=4*scale, fill="#fffdf8")
    txt(x2-14,y2-16,credit,13,"#6b6560",anchor="rm")

    return canvas.resize((WIDTH,HEIGHT),Image.Resampling.LANCZOS)


def _decorate_location_map(img, credit="USGS The National Map"):
    """The map-only panel for the HTML Sighting Card: no baked-in buttons or text."""
    from PIL import Image, ImageDraw, ImageFont, ImageOps
    size = HEIGHT * 2
    panel = ImageOps.fit(img.convert("RGB"), (size, size),
                         method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))
    center = size // 2
    overlay = Image.new("RGBA", panel.size)
    draw = ImageDraw.Draw(overlay)
    def circle(radius, fill=None, outline=None, width=1):
        draw.ellipse((center-radius, center-radius, center+radius, center+radius),
                     fill=fill, outline=outline, width=width)
    circle(64, (181, 80, 42, 24), (181, 80, 42, 100), 3)
    circle(37, "#ffffff")
    circle(29, RUST)
    circle(8, "#fffdf8")
    panel = Image.alpha_composite(panel.convert("RGBA"), overlay).convert("RGB")
    draw = ImageDraw.Draw(panel)
    font = ImageFont.load_default(size=28)
    width = draw.textlength(credit, font=font)
    draw.rounded_rectangle((size-width-30, size-53, size-10, size-10),
                           radius=7, fill="#fffdf8")
    draw.text((size-20, size-31), credit, font=font, fill="#6b6560", anchor="rm")
    return panel.resize((HEIGHT, HEIGHT), Image.Resampling.LANCZOS)


@lru_cache(maxsize=32)
def map_png(lat, lng, sighting=None, map_only=False):
    """Render once per sighting per polling run, not once per recipient.

    Any map outage or missing optional local dependency must not stop alerts.
    """
    if (sighting is not None or map_only) and os.environ.get("SKETCH_MAP_PREVIEW") == "1":
        try:
            from sketch_map import render_sketch
            sketch = render_sketch(lat, lng)
            img = (_decorate_location_map(sketch, "© OpenStreetMap contributors") if map_only
                   else _decorate_map(sketch, sighting, "© OpenStreetMap contributors"))
            out = io.BytesIO()
            img.save(out, format="PNG", optimize=True)
            print("TURKEY_SKETCH_RENDER success", file=sys.stderr, flush=True)
            return out.getvalue()
        except Exception as exc:
            print(f"TURKEY_SKETCH_RENDER fallback: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
            if os.environ.get("REQUIRE_SKETCH_PREVIEW") == "1":
                return None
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
        styled = _style_map(img)
        img = _decorate_location_map(styled) if map_only else _decorate_map(styled, sighting)
        out = io.BytesIO()
        img.save(out, format="PNG", optimize=True)
        return out.getvalue()
    except Exception as exc:
        print(f"Alert map unavailable: {type(exc).__name__}: {exc}", file=sys.stderr)
        return None


def map_directory():
    """Store images on the same persistent volume as subscriber data."""
    base = os.path.dirname(os.path.abspath(__file__))
    subs = os.environ.get("SUBSCRIBERS_FILE", os.path.join(base, "subscribers.json"))
    return os.environ.get("ALERT_MAP_DIR") or os.path.join(
        os.path.dirname(os.path.abspath(subs)), "alert-maps")


def hosted_map_url(app_url, lat, lng, sighting=None, map_only=False):
    """Publish a content-addressed PNG without subscriber data in its URL."""
    png = map_png(lat, lng, sighting, map_only)
    return _publish_png(app_url, png)


def _publish_png(app_url, png):
    if png is None:
        return None
    name = hashlib.sha256(png).hexdigest() + ".png"
    path = os.path.join(map_directory(), name)
    tmp = None
    try:
        os.makedirs(map_directory(), exist_ok=True)
        if not os.path.isfile(path):
            with tempfile.NamedTemporaryFile(dir=map_directory(), delete=False) as out:
                tmp = out.name
                out.write(png)
            os.replace(tmp, path)
        return app_url.rstrip("/") + "/alert-maps/" + name
    except OSError as exc:
        print(f"Alert map storage unavailable: {exc}", file=sys.stderr)
        return None
    finally:
        if tmp is not None and os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def read_hosted_map(name):
    if not re.fullmatch(r"[0-9a-f]{64}\.png", name):
        return None
    try:
        with open(os.path.join(map_directory(), name), "rb") as image:
            return image.read()
    except OSError:
        return None


def _recap_map_geometry(points):
    """Web Mercator extent and projected point pixels, with generous margins."""
    radius = 6378137
    projected = [(n, radius*math.radians(lng),
                  radius*math.asinh(math.tan(math.radians(lat)))) for n, lat, lng in points]
    xs, ys = [p[1] for p in projected], [p[2] for p in projected]
    cx, cy = (min(xs)+max(xs))/2, (min(ys)+max(ys))/2
    half_width = max(7500, (max(xs)-min(xs))/2 * 1.25,
                     (max(ys)-min(ys))/2 * WIDTH/HEIGHT*1.25)
    half_height = half_width*HEIGHT/WIDTH
    bbox = (cx-half_width, cy-half_height, cx+half_width, cy+half_height)
    pixels = [(n, (x-bbox[0])/(bbox[2]-bbox[0])*WIDTH,
               (bbox[3]-y)/(bbox[3]-bbox[1])*HEIGHT) for n,x,y in projected]
    return bbox, pixels


@lru_cache(maxsize=32)
def recap_map_png(points):
    """A single map containing numbered pins matched to the recap's list."""
    if not points:
        return None
    from PIL import Image, ImageDraw, ImageFont
    bbox, pixels = _recap_map_geometry(points)
    url = MAP_URL + "?" + urllib.parse.urlencode({
        "bbox": ",".join(str(round(v, 3)) for v in bbox),
        "bboxSR": 3857, "imageSR": 3857, "size": f"{WIDTH},{HEIGHT}",
        "format": "png24", "f": "image",
    })
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "TurkeyAlert/1.0 (+https://turkeyalert.com)",
                                                   "Accept": "image/png"})
        with urllib.request.urlopen(req, timeout=8) as response:
            raw = response.read(2_000_001)
        if len(raw) > 2_000_000 or not raw.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("Unexpected map response")
        with Image.open(io.BytesIO(raw)) as original:
            if original.size != (WIDTH, HEIGHT):
                raise ValueError("Unexpected map dimensions")
            img = _style_map(original)
        credit = "USGS The National Map"
    except Exception as exc:
        # A geographically projected point plot is a useful, honest fallback.
        # No fabricated roads or landmarks; individual map links remain.
        print(f"Daily recap basemap unavailable: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        img = Image.new("RGB", (WIDTH, HEIGHT), PAPER)
        draw = ImageDraw.Draw(img)
        for x in range(0, WIDTH, 60):
            draw.line((x,0,x,HEIGHT), fill=BORDER)
        for y in range(0, HEIGHT, 60):
            draw.line((0,y,WIDTH,y), fill=BORDER)
        credit = "Location plot · basemap unavailable"
    # Render the markers on a larger canvas, to keep numbers legible.
    scale = 2
    img = img.resize((WIDTH*scale, HEIGHT*scale), Image.Resampling.LANCZOS)
    draw = ImageDraw.Draw(img)
    occupied = []
    markers = []
    for n, px, py in pixels:
        # Avoid collisions while retaining the exact geographic anchor with
        # a short leader line. Coincident observations get separate numbers.
        label = str(n)
        radius = 13 if len(label) <= 2 else 16
        candidates = [(px,py)]
        for distance in (28, 55, 85, 115):
            candidates.extend((px + distance*math.cos(math.radians(deg)),
                               py + distance*math.sin(math.radians(deg))) for deg in range(0,360,45))
        position = next(((x,y) for x,y in candidates
                         if radius+5 <= x <= WIDTH-radius-5 and radius+5 <= y <= HEIGHT-radius-38
                         and all(math.hypot(x-ox,y-oy)>=radius+other+3
                                 for ox,oy,other in occupied)), (px,py))
        occupied.append((*position,radius))
        markers.append((n, px,py,*position,radius))
    for n,px,py,x,y,radius in markers:
        if math.hypot(x-px,y-py)>1:
            draw.line((round(px*scale),round(py*scale),round(x*scale),round(y*scale)),
                      fill=RUST,width=2*scale)
            draw.ellipse(((px-2)*scale,(py-2)*scale,(px+2)*scale,(py+2)*scale),fill=RUST)
    for n,px,py,x,y,radius in markers:
        draw.ellipse(((x-radius)*scale,(y-radius)*scale,(x+radius)*scale,(y+radius)*scale),
                     fill=RUST,outline="#fffdf8",width=3*scale)
        draw.text((x*scale,y*scale),str(n),font=ImageFont.load_default(size=14*scale),
                  fill="#ffffff",anchor="mm",stroke_width=1,stroke_fill="#ffffff")
    font=ImageFont.load_default(size=12*scale)
    width=draw.textlength(credit,font=font)
    draw.rounded_rectangle((WIDTH*scale-width-16, (HEIGHT-26)*scale,
                            (WIDTH-5)*scale, (HEIGHT-5)*scale),radius=4*scale,fill="#fffdf8")
    draw.text(((WIDTH-10)*scale,(HEIGHT-15)*scale),credit,fill="#6b6560",font=font,anchor="rm")
    out=io.BytesIO()
    img.save(out,format="PNG",optimize=True)
    return out.getvalue()


def hosted_recap_map_url(app_url, points):
    png = recap_map_png(tuple(points))
    return _publish_png(app_url, png) if png else None
