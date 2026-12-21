"""Small, north-up field maps drawn from real OpenStreetMap geometry."""
import json
import math
import urllib.parse
import urllib.request
from functools import lru_cache

LAND = "#f2eee2"
GREEN = "#d7dfc6"
WATER = "#a4c4cc"
ROAD_EDGE = "#b4a997"
ROAD = "#fffdf7"
MAIN = "#e5c79a"
INK = "#534c41"
W, H = 848, 776
SPAN = 6000  # metres across the map panel
ROAD_ORDER = {"residential": 0, "unclassified": 0, "tertiary": 1,
              "secondary": 2, "primary": 3, "trunk": 4, "motorway": 5}


def _bounds(lat, lng):
    dy = SPAN * H / W / 2 / 111320
    dx = SPAN / 2 / (111320 * max(.087, math.cos(math.radians(lat))))
    return lat-dy, lng-dx, lat+dy, lng+dx


@lru_cache(maxsize=32)
def fetch_features(lat, lng):
    # A single small read-only OSM API request for this preview.
    import xml.etree.ElementTree as ET
    south, west, north, east = _bounds(lat, lng)
    bbox = ",".join(f"{v:.6f}" for v in (west,south,east,north))
    url = "https://api.openstreetmap.org/api/0.6/map?bbox=" + bbox
    req = urllib.request.Request(url, headers={
        "User-Agent":"TurkeyAlert/1.0 (+https://turkeyalert.com)",
        "Accept":"application/xml"})
    with urllib.request.urlopen(req, timeout=25) as response:
        raw = response.read(25_000_001)
    if len(raw)>25_000_000:
        raise ValueError("OSM response too large")
    root = ET.fromstring(raw)
    nodes = {n.attrib["id"]:{"lat":float(n.attrib["lat"]),"lon":float(n.attrib["lon"])}
             for n in root.findall("node")}
    def tags(el):
        return {t.attrib["k"]:t.attrib["v"] for t in el.findall("tag")}
    ways = {}
    elements = []
    for way in root.findall("way"):
        refs = [n.attrib["ref"] for n in way.findall("nd")]
        if not all(ref in nodes for ref in refs):
            continue
        el = {"type":"way","tags":tags(way),"geometry":[nodes[ref] for ref in refs]}
        ways[way.attrib["id"]] = el
        elements.append(el)
    for rel in root.findall("relation"):
        t = tags(rel)
        if t.get("natural") != "water":
            continue
        elements.append({"type":"relation","tags":t,"members":[
            {"role":m.attrib.get("role"),"geometry":ways[m.attrib["ref"]]["geometry"]}
            for m in rel.findall("member") if m.attrib.get("type")=="way" and m.attrib["ref"] in ways]})
    for n in root.findall("node"):
        t=tags(n)
        if t.get("place") in ("city","town","village","suburb"):
            elements.append({"type":"node","tags":t,**nodes[n.attrib["id"]]})
    return elements


def render_features(lat, lng, elements):
    from PIL import Image, ImageDraw, ImageFont
    img = Image.new("RGB", (W,H), LAND)
    draw = ImageDraw.Draw(img)
    south, west, north, east = _bounds(lat,lng)

    def project(p):
        return ((p["lon"]-west)/(east-west)*W, (north-p["lat"])/(north-south)*H)

    def geometry(el):
        return [project(p) for p in el.get("geometry",[]) if p and "lat" in p and "lon" in p]

    def polygon(points, color):
        if len(points)>3 and points[0]==points[-1]:
            draw.polygon(points, fill=color)

    def line(points, color, width):
        if len(points)>1:
            draw.line(points, fill=color, width=width, joint="curve")

    roads, labels = [], []
    for el in elements:
        tags = el.get("tags",{})
        pts = geometry(el)
        if tags.get("highway") in ROAD_ORDER and len(pts)>1:
            roads.append((ROAD_ORDER[tags["highway"]],pts,tags))
        elif tags.get("natural")=="water":
            polygon(pts,WATER)
            # Join actual relation outer segments, never invent a closing edge.
            if el.get("type")=="relation":
                rings=[geometry(m) for m in el.get("members",[]) if m.get("role")=="outer"]
                rings=[r for r in rings if len(r)>1]
                while rings:
                    ring=rings.pop()
                    while ring[0]!=ring[-1]:
                        match=next((i for i,r in enumerate(rings) if r[0]==ring[-1] or r[-1]==ring[-1]),None)
                        if match is None: break
                        r=rings.pop(match)
                        if r[-1]==ring[-1]: r.reverse()
                        ring+=r[1:]
                    polygon(ring,WATER)
        elif tags.get("natural")=="wood" or tags.get("landuse") in ("forest","grass","meadow") or tags.get("leisure")=="park":
            polygon(pts,GREEN)
        elif tags.get("place") and tags.get("name") and "lat" in el:
            labels.append((0,project(el),tags["name"],34))
    for el in elements:
        tags=el.get("tags",{})
        if tags.get("waterway"):
            pts=geometry(el)
            line(pts,WATER,11 if tags["waterway"]=="river" else 4)
            if tags["waterway"]=="river" and tags.get("name") and pts:
                labels.append((2,pts[len(pts)//2],tags["name"],23))
    for rank,pts,tags in sorted(roads,key=lambda r:r[0]):
        width=(3,5,8,10,13,15)[rank]
        line(pts,ROAD_EDGE,width+2)
        line(pts,MAIN if rank>=3 else ROAD,width)
        name=tags.get("ref") or tags.get("name")
        if rank>=1 and name:
            # Label at a real vertex inside the map, not an invented location.
            inside=[p for p in pts if 65<p[0]<W-65 and 55<p[1]<H-55]
            if inside:
                labels.append((1 if rank>=3 else 3,inside[len(inside)//2],name,25 if rank>=3 else 22))
    if not roads and not any(e.get("tags",{}).get("waterway") for e in elements):
        raise ValueError("Insufficient map features")
    occupied=[(W/2-50,H/2-50,W/2+50,H/2+50),(W-90,0,W,100),(0,H-60,W,H)]
    seen=set()
    for priority,(x,y),name,size in sorted(labels,key=lambda a:a[0]):
        if name in seen or len(seen)>=9: continue
        font=ImageFont.load_default(size=size)
        name=name if len(name)<=32 else name[:29]+"…"
        box=draw.textbbox((x,y),name,font=font,anchor="mm",stroke_width=3)
        box=(box[0]-7,box[1]-4,box[2]+7,box[3]+4)
        if box[0]<8 or box[1]<8 or box[2]>W-8 or box[3]>H-8: continue
        if any(box[0]<b[2] and box[2]>b[0] and box[1]<b[3] and box[3]>b[1] for b in occupied): continue
        draw.text((x,y),name,font=font,anchor="mm",fill=INK,stroke_width=3,stroke_fill=LAND)
        occupied.append(box)
        seen.add(name)
    # North arrow and a true one-kilometre scale.
    draw.line((W-40,67,W-40,25),fill=INK,width=3)
    draw.polygon([(W-40,18),(W-49,35),(W-31,35)],fill=INK)
    draw.text((W-40,83),"N",font=ImageFont.load_default(size=23),fill=INK,anchor="mm")
    length=W/SPAN*1000
    draw.line((22,H-35,22+length,H-35),fill=INK,width=4)
    for x in (22,22+length):
        draw.line((x,H-42,x,H-28),fill=INK,width=3)
    draw.text((22,H-53),"1 km",font=ImageFont.load_default(size=21),fill=INK)
    return img


def render_sketch(lat,lng):
    return render_features(lat,lng,fetch_features(lat,lng))
