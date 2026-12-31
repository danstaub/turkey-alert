#!/usr/bin/env python3
"""
Turkey alert - per-town version

Anyone can sign up at the signup page (server.py), pick a town, and get
emailed when a Wild Turkey is reported near that town. Not just Roswell.

How it works
------------
1. Signup: server.py stores each subscriber with a town, lat, lng,
   dist_km (40 km = 25 miles) in subscribers.json.
2. Poll: this script groups subscribers by location, then checks eBird
   once per unique location:
   GET /v2/data/obs/geo/recent/wiltur?lat=..&lng=..&dist=40&back=7
   Auth: x-ebirdapitoken header. Free key: https://ebird.org/api/keygen
3. Dedupe: seen checklist IDs are stored in seen.json, keyed by
   location + checklist ID, so a sighting alerts once per town.
4. Email: POST https://api.resend.com/emails, one call per subscriber.
   Resend free tier: 3,000 emails/month, 100/day, no card.
   Each sighting costs one email per subscriber in that town.
   FROM must be on a verified domain in Resend: danstaub.com.

Run it
-------
  cp .env.example .env   # fill in keys, FROM_EMAIL, APP_URL
  python3 server.py                 # signup page on http://localhost:8000
  python3 turkey_alert.py --seed    # first run: mark current sightings seen, send nothing
  python3 turkey_alert.py           # check once, email subscribers on new sightings
  python3 turkey_alert.py --dry-run # show who would be emailed, send nothing

Schedule the poller every 30 min (eBird checklists lag ~1 hr):
  */30 * * * * cd /path/to/turkey-alert && /usr/bin/python3 turkey_alert.py >> turkey-alert.log 2>&1

Env vars (or put them in .env, loaded automatically if present):
  EBIRD_API_KEY       required, from https://ebird.org/api/keygen
  RESEND_API_KEY      required, from https://resend.com/api-keys
  FROM_EMAIL          required, e.g. dan@danstaub.com (verified domain)
  APP_URL             required, e.g. https://turkeyalert.com (for unsubscribe links)
  SUBSCRIBERS_FILE    optional, default subscribers.json next to this script
  BACK_DAYS, STATE_FILE  optional (defaults below)
"""

import html
import math
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import urllib.error
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from alert_maps import (directions_url, hosted_map_url, hosted_recap_map_url,
                        inat_public_coordinates, map_png, valid_coordinates)
from alert_preferences import (DATA_LOCK, atomic_json, frequency_for, preferences_url, recap_path)
from daily_recaps import run_due, run_scheduler

BASE = os.path.dirname(os.path.abspath(__file__))
BACK_DAYS = int(os.environ.get("BACK_DAYS", "7"))
STATE_FILE = os.environ.get("STATE_FILE", os.path.join(BASE, "seen.json"))
SUBSCRIBERS_FILE = os.environ.get("SUBSCRIBERS_FILE", os.path.join(BASE, "subscribers.json"))

RESEND_URL = "https://api.resend.com/emails"
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# Roswell fallback for old subscriber entries that have no lat/lng
DEFAULT_LAT, DEFAULT_LNG, DEFAULT_TOWN = 34.0232, -84.3616, "Roswell, GA"


def load_dotenv():
    path = os.path.join(BASE, ".env")
    if not os.path.exists(path):
        return
    for line in open(path):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def _load_state_data():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def load_state():
    """Return (seen, seeded_towns).

    seen: set of "lat,lng:subId" already alerted (or seeded).
    seeded_towns: set of "lat,lng" locations that have been seeded once,
    so a town with zero sightings on its first check is not re-seeded
    (and its first real sighting swallowed) on the next check.
    Old state files have only "seen", which loads as an empty seeded set.
    """
    data = _load_state_data()
    return set(data.get("seen", [])), set(data.get("seeded_towns", []))


def load_recent_alerts():
    """Sightings alerted recently, for near-duplicate suppression."""
    recent = _load_state_data().get("recent_alerts", [])
    return recent if isinstance(recent, list) else []


def load_seen():
    seen, _ = load_state()
    return seen


def save_state(seen, seeded_towns, recent_alerts=None):
    with DATA_LOCK:
        # Signup seeding also writes this state; preserve concurrent additions.
        previous_seen, previous_towns = load_state()
        if recent_alerts is None:
            recent_alerts = load_recent_alerts()
        else:
            # Merge anchors a concurrent writer recorded, deduped by key.
            known = {(r.get("town_key"), r.get("subId")) for r in recent_alerts}
            recent_alerts = recent_alerts + [
                r for r in load_recent_alerts()
                if (r.get("town_key"), r.get("subId")) not in known
            ]
        atomic_json(STATE_FILE, {"seen": sorted(seen | previous_seen),
                                 "seeded_towns": sorted(seeded_towns | previous_towns),
                                 "recent_alerts": _prune_recent_alerts(recent_alerts),
                                 "updated": datetime.now(timezone.utc).isoformat()})


def save_seen(seen):
    _, seeded_towns = load_state()
    save_state(seen, seeded_towns)


def seed_location(lat, lng, dist_km=40):
    """Mark a town's current sightings as seen, send nothing.

    Used when a new town appears, so a new subscriber does not get a
    dump of days-old sightings minutes after signing up. Returns True
    if the town was seeded, False if the eBird check failed (caller
    should fall back to the poller's per-group seed). Never raises,
    and never exits, so a signup is never blocked by this.
    """
    load_dotenv()
    api_key = os.environ.get("EBIRD_API_KEY")
    lat, lng = round(float(lat), 4), round(float(lng), 4)
    try:
        obs_list = fetch_all_sightings(api_key, lat, lng, dist_km)
    except BaseException as e:
        # fetch_turkeys returns [] on an eBird error now, so this is
        # just a backstop for anything unexpected.
        print(f"Seed for {lat},{lng} failed: {e}", file=sys.stderr)
        return False
    seen, seeded_towns = load_state()
    for o in obs_list:
        if o.get("subId"):
            seen.add(f"{lat},{lng}:{o['subId']}")
    seen.add(f"{lat},{lng}:inat-seeded")
    seeded_towns.add(f"{lat},{lng}")
    save_state(seen, seeded_towns)
    print(f"Seeded {lat},{lng}: marked {len(obs_list)} current sighting(s) as seen.")
    return True


def load_subscribers():
    try:
        with open(SUBSCRIBERS_FILE) as f:
            data = json.load(f)
        subs = data if isinstance(data, list) else data.get("subscribers", [])
    except (FileNotFoundError, json.JSONDecodeError):
        return []
    out = []
    for s in subs:
        email = s.get("email", "").lower()
        if not EMAIL_RE.match(email):
            continue
        out.append({
            "email": email,
            "town": s.get("town") or DEFAULT_TOWN,
            "lat": float(s.get("lat") or DEFAULT_LAT),
            "lng": float(s.get("lng") or DEFAULT_LNG),
            "dist_km": int(s.get("dist_km") or 40),
            "frequency": s.get("frequency", "instant"),
            "frequency_changed_at": s.get("frequency_changed_at"),
            "subscribed_at": s.get("subscribed_at"),
        })
    return out



def _haversine_km(lat1, lng1, lat2, lng2):
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


# Near-duplicate suppression: the same flock reported on two checklists
# minutes apart (e.g. a birder driving) should alert once per town.
# Same species and count, within 2 miles and 30 minutes observed time.
NEAR_DUP_MAX_KM = 2 * 1.609344
NEAR_DUP_MAX_MINUTES = 30
RECENT_ALERT_KEEP_DAYS = 2


def _parse_obs_dt(value):
    """Observation timestamp as naive datetime, or None if date-only/bad."""
    text = str(value or "").strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text[:19], fmt)
        except ValueError:
            continue
    return None


def _obs_count(obs):
    try:
        n = int(obs.get("howMany"))
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _alert_anchor(town_key, obs):
    """Record of an alerted sighting, stored in seen.json recent_alerts."""
    return {
        "town_key": town_key,
        "subId": obs.get("subId"),
        "species": obs.get("species") or "turkey",
        "howMany": _obs_count(obs),
        "lat": obs.get("lat"),
        "lng": obs.get("lng"),
        "obsDt": obs.get("obsDt"),
        "alerted_at": datetime.now(timezone.utc).isoformat(),
    }


def is_near_duplicate(town_key, obs, recent_alerts):
    """True if obs matches an already-alerted sighting for this town:
    same species, same reported count, <=2 miles apart, observed
    within 30 minutes. Missing count, coords, or time never suppresses,
    so iNaturalist sightings (no count) always alert."""
    count = _obs_count(obs)
    when = _parse_obs_dt(obs.get("obsDt"))
    if count is None or when is None or obs.get("lat") is None or obs.get("lng") is None:
        return False
    species = obs.get("species") or "turkey"
    for r in recent_alerts:
        if r.get("town_key") != town_key or r.get("subId") == obs.get("subId"):
            continue
        if (r.get("species") or "turkey") != species or r.get("howMany") != count:
            continue
        if r.get("lat") is None or r.get("lng") is None:
            continue
        other_when = _parse_obs_dt(r.get("obsDt"))
        if other_when is None:
            continue
        if abs((when - other_when).total_seconds()) > NEAR_DUP_MAX_MINUTES * 60:
            continue
        if _haversine_km(obs["lat"], obs["lng"], r["lat"], r["lng"]) <= NEAR_DUP_MAX_KM:
            return True
    return False


def _prune_recent_alerts(recent_alerts, now=None):
    """Drop anchors too old to suppress anything (observed >2 days ago,
    or unparseable and alerted >2 days ago)."""
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    cutoff = now - timedelta(days=RECENT_ALERT_KEEP_DAYS)
    kept = []
    for r in recent_alerts:
        when = _parse_obs_dt(r.get("obsDt"))
        if when is None:
            alerted = str(r.get("alerted_at") or "")[:19].replace("T", " ")
            when = _parse_obs_dt(alerted)
        if when is not None and when >= cutoff:
            kept.append(r)
    return kept


def _ebird_point(api_key, lat, lng, dist_km, back_days, strict=False, max_results=50):
    url = (
        "https://api.ebird.org/v2/data/obs/geo/recent/wiltur"
        f"?lat={lat}&lng={lng}&dist={min(dist_km, 50)}&back={back_days}"
        f"&maxResults={max_results}&includeProvisional=false"
    )
    req = urllib.request.Request(url, headers={"x-ebirdapitoken": api_key, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except (urllib.error.HTTPError, urllib.error.URLError) as e:
        print(f"eBird request failed for {lat},{lng}: {e}", file=sys.stderr)
        if strict:
            raise
        return []


def fetch_ebird(api_key, lat, lng, dist_km, back_days=None, strict=False, max_results=50):
    """eBird sightings within dist_km. eBird caps dist at 50 km, so wider
    rural radii query a ring of offset points and filter by distance."""
    if not api_key:
        return []
    back_days = BACK_DAYS if back_days is None else back_days
    points = [(lat, lng)]
    if dist_km > 50:
        offset = dist_km - 40  # ring points reach dist_km + 10, filtered below
        for deg in range(0, 360, 45):
            dlat = offset * math.cos(math.radians(deg)) / 111.0
            dlng = offset * math.sin(math.radians(deg)) / (111.0 * max(math.cos(math.radians(lat)), 0.2))
            points.append((lat + dlat, lng + dlng))
    out, seen_ids = [], set()
    for i, (plat, plng) in enumerate(points):
        if i:
            time.sleep(1)
        for o in _ebird_point(api_key, plat, plng, dist_km, back_days, strict=strict, max_results=max_results):
            sid = o.get("subId")
            if sid in seen_ids:
                continue
            if o.get("lat") is not None and _haversine_km(lat, lng, o["lat"], o["lng"]) > dist_km:
                continue
            seen_ids.add(sid)
            o["source"] = "ebird"
            out.append(o)
    return out


def _inat_observed_date(record):
    """Observation date from an iNaturalist record, or None if undated."""
    raw = str(record.get("time_observed_at") or record.get("observed_on") or "")[:10]
    try:
        return datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        return None


def fetch_inaturalist(lat, lng, dist_km, days=None, taxon="Meleagris gallopavo", species="turkey"):
    """Research-grade Wild Turkey observations from iNaturalist, normalized
    to the eBird observation shape. Rural coverage eBird misses.

    Freshness is judged on the observed date, not only the created date:
    an old observation newly uploaded, or newly identified to research
    grade, must not go out as a new sighting. The observed cutoff matches
    the eBird lookback (BACK_DAYS, default 7), so a sighting seen a few
    days ago and posted late still alerts, and anything older does not.
    """
    days = BACK_DAYS if days is None else days
    observed_since = (datetime.now(timezone.utc) - timedelta(days=days)).date()
    since = observed_since.strftime("%Y-%m-%d")
    params = {
        "taxon_name": taxon, "lat": lat, "lng": lng,
        "radius": dist_km, "quality_grade": "research",
        "created_d1": since, "d1": since,
        "order_by": "created_at", "order": "desc",
        "per_page": 50,
    }
    url = "https://api.inaturalist.org/v1/observations?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "turkey-alert/1.0 (danstaub.com)"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.load(resp)
    except (urllib.error.HTTPError, urllib.error.URLError) as e:
        print(f"iNaturalist request failed for {lat},{lng}: {e}", file=sys.stderr)
        return []
    out = []
    for r in data.get("results", []):
        # Client-side guard in case the API returns a record outside the
        # observed window (stale upload, re-identification, undated).
        # Dropped here, so it never reaches the seen-state or an inbox,
        # and cannot re-trigger on later polls.
        observed = _inat_observed_date(r)
        if observed is None or observed < observed_since:
            continue
        when = (r.get("time_observed_at") or r.get("observed_on") or "")[:16].replace("T", " ")
        out.append({
            "subId": f"inat-{r['id']}", "source": "inaturalist", "species": species,
            "howMany": None, "locName": r.get("place_guess") or "nearby",
            "obsDt": when, "url": r.get("uri") or f"https://www.inaturalist.org/observations/{r['id']}",
            **inat_public_coordinates(r),
        })
    return out


def fetch_recap_sightings(api_key, lat, lng, dist_km, start, cutoff):
    """Fetch a broad source window; the recap filters exact timestamps itself."""
    if not api_key:
        raise RuntimeError("EBIRD_API_KEY not configured")
    # Back 3 calendar days covers a full 24-hour UTC window even near
    # time-zone boundaries; remove the instant-alert 50-result cap.
    out = fetch_ebird(api_key, lat, lng, dist_km, back_days=3, strict=True, max_results=10000)
    params = {
        "taxon_name": "Meleagris gallopavo", "lat": lat, "lng": lng,
        "radius": dist_km, "quality_grade": "research",
        "d1": (start - timedelta(days=1)).date().isoformat(),
        "d2": (cutoff + timedelta(days=1)).date().isoformat(),
        "order_by": "observed_on", "order": "desc", "per_page": 200,
    }
    for page in range(1, 101):
        params["page"] = page
        url = "https://api.inaturalist.org/v1/observations?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"User-Agent": "turkey-alert/1.0 (danstaub.com)"})
        with urllib.request.urlopen(req, timeout=30) as response:
            data = json.load(response)
        records = data["results"]
        for r in records:
            observed = r.get("time_observed_at") or r.get("observed_on") or ""
            out.append({"subId": f"inat-{r['id']}", "source": "inaturalist", "howMany": None,
                        "locName": r.get("place_guess") or "nearby", "obsDt": observed[:16].replace("T", " "),
                        "observed_at": observed, "url": r.get("uri") or f"https://www.inaturalist.org/observations/{r['id']}",
                        **inat_public_coordinates(r)})
        if len(records) < 200 or page*200 >= data.get("total_results", page*200):
            return out
        time.sleep(1)
    raise RuntimeError("iNaturalist recap pagination exceeded safety bound")


def fetch_all_sightings(api_key, lat, lng, dist_km):
    return fetch_ebird(api_key, lat, lng, dist_km) + fetch_inaturalist(lat, lng, dist_km)


def coyote_alert_emails():
    """Operator-only coyote alerts. Dan names the users; no public signup.
    The list lives in code so Dan just tells Kev who to add."""
    coded = {"mad.deese@gmail.com", "avp.porter@gmail.com"}
    coded |= {e.strip().lower() for e in os.environ.get("COYOTE_ALERT_EMAILS", "").split(",") if e.strip()}
    return coded


def fetch_coyotes(lat, lng, dist_km):
    return fetch_inaturalist(lat, lng, dist_km, taxon="Canis latrans", species="coyote")


# Adaptive radius: 25 miles where reporting is healthy, wider where sparse.
RADIUS_TIERS_KM = (40, 80, 120)
RADIUS_LOCKED_EMAILS = {"avp.porter@gmail.com"}  # Dan: leave Porter at his radius
RADIUS_MIN_REPORTS = 6  # combined reports in the lookback window


def _report_count(api_key, lat, lng, dist_km):
    """Recent report volume: iNaturalist 90 days + eBird 30 days."""
    count = len(fetch_inaturalist(lat, lng, dist_km, days=90))
    if api_key:
        # Center point only (eBird caps at 50 km): density signal, not coverage,
        # and keeps signup fast instead of querying the full ring per tier.
        count += len(_ebird_point(api_key, lat, lng, dist_km, back_days=30))
    return count


def choose_radius_km(lat, lng):
    """Smallest tier with enough recent reports; widest tier if none qualify.
    Never raises: any failure keeps the standard 40 km."""
    load_dotenv()
    api_key = os.environ.get("EBIRD_API_KEY")
    try:
        for dist_km in RADIUS_TIERS_KM:
            if _report_count(api_key, lat, lng, dist_km) >= RADIUS_MIN_REPORTS:
                return dist_km
    except Exception as e:
        print(f"Radius choice failed for {lat},{lng}: {e}", file=sys.stderr)
        return 40
    return RADIUS_TIERS_KM[-1]


def effective_radius_km(lat, lng, stored_km):
    """Radius for an existing subscriber location, cached a week so the
    poller does not re-measure density every 30 minutes. A stored radius
    wider than the measured one is kept."""
    cache_file = os.path.join(os.path.dirname(STATE_FILE) or BASE, "radius_cache.json")
    key = f"{round(lat, 4)},{round(lng, 4)}"
    try:
        with open(cache_file) as f:
            cache = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        cache = {}
    entry = cache.get(key) or {}
    fresh = time.time() - entry.get("checked_at", 0) < 7 * 86400
    if fresh and entry.get("dist_km"):
        return max(stored_km, entry["dist_km"]), False
    chosen = choose_radius_km(lat, lng)
    # Expanded = this location just widened beyond what it was seeded at,
    # so the caller seeds the wider ring instead of alerting its backlog.
    expanded = chosen > max(stored_km, entry.get("dist_km") or 0)
    cache[key] = {"dist_km": chosen, "checked_at": time.time()}
    try:
        with open(cache_file, "w") as f:
            json.dump(cache, f, indent=2)
    except OSError as e:
        print(f"Radius cache write failed: {e}", file=sys.stderr)
    return max(stored_km, chosen), expanded


def persist_widened_radius(lat, lng, dist_km):
    """Write a widened radius back to subscribers.json so the account
    itself carries it, not just the poller's weekly cache."""
    with DATA_LOCK:
        try:
            with open(SUBSCRIBERS_FILE) as f:
                data = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            return
        subs = data if isinstance(data, list) else data.get("subscribers", [])
        changed = 0
        for sub in subs:
            try:
                same = (round(float(sub.get("lat") or 0), 4) == round(lat, 4)
                        and round(float(sub.get("lng") or 0), 4) == round(lng, 4))
            except (TypeError, ValueError):
                continue
            if same and int(sub.get("dist_km") or 40) < dist_km:
                sub["dist_km"] = dist_km
                changed += 1
        if changed:
            atomic_json(SUBSCRIBERS_FILE, data)
            print(f"Widened stored radius to {dist_km} km for {changed} subscriber(s) at {lat},{lng}.")


def _format_seen(when):
    """eBird obsDt looks like '2026-12-05 13:05' -> 'Dec 5 at 1:05 PM'."""
    try:
        return datetime.strptime(when, "%Y-%m-%d %H:%M").strftime("%b %-d at %-I:%M %p")
    except (ValueError, TypeError):
        pass
    try:
        return datetime.strptime(when, "%Y-%m-%d").strftime("%b %-d")
    except (ValueError, TypeError):
        return when


def _display_sighting_location(raw):
    """Clean eBird's generated US address names without guessing a street or city."""
    value = str(raw or "Nearby")
    generated = re.fullmatch(
        r"US-([A-Z]{2})-([^-]+)-(.+?)\s+-\s+[-+]?\d+(?:\.\d+)?x[-+]?\d+(?:\.\d+)?",
        value,
    )
    if generated:
        state, city, place = generated.groups()
        return place.strip(), f"{city.strip()}, {state}"
    return value, ""


def build_email_payload(to_email, from_email, app_url, obs, town, preview_card=False):
    """Render one mobile-first Sighting Card, with an optional map-only panel."""
    try:
        n = int(obs.get("howMany") or 0)
        count = str(n) if n > 0 else ""
    except (ValueError, TypeError):
        count = ""
    is_coyote = obs.get("species") == "coyote"
    species = ("Coyote" if count == "1" else "Coyotes") if is_coyote else ("Wild turkey" if count == "1" else "Wild turkeys")
    headline = f"{count + ' ' if count else ''}{species} near {town}"
    when = str(_format_seen(obs.get("obsDt") or "recently"))
    place, locality = _display_sighting_location(obs.get("locName") or f"Near {town}")
    location = ", ".join(x for x in (place, locality) if x)
    point = valid_coordinates(obs.get("lat"), obs.get("lng"))
    coords = f"{point[0]}, {point[1]}" if point else ""
    is_inat = obs.get("source") == "inaturalist"
    sid = str(obs.get("subId") or "")
    if is_inat:
        checklist_url = obs.get("url") or (
            "https://www.inaturalist.org/observations/" + urllib.parse.quote(sid.removeprefix("inat-"), safe="")
            if sid else "https://www.inaturalist.org/observations"
        )
    else:
        checklist_url = ("https://ebird.org/checklist/" + urllib.parse.quote(sid, safe="")
                         if sid else "https://ebird.org/species/wiltur")
    view_label = "Open on iNaturalist" if is_inat else "Open on eBird"
    subject = f"Coyote spotted near {town}" if is_coyote else f"Wild Turkey spotted near {town}"
    unsub = f"{app_url.rstrip('/')}/unsubscribe?email={urllib.parse.quote(to_email)}"
    add_town = f"{app_url.rstrip('/')}/?email={urllib.parse.quote(to_email)}"
    prefs = preferences_url(app_url, to_email)
    reply_line = ("Seen one yourself? Just reply to this email with a photo or story. I read every one. — Dan" if is_coyote
                  else "Have a turkey story? Just reply to this email. I read every one. — Dan")
    image_url = hosted_map_url(app_url, *point, map_only=True) if point else None

    # Use a real HTML card for text and actions so images can be blocked or
    # scaled without losing sighting details. At narrow widths the two
    # inline-block panels wrap even in clients that strip media queries.
    esc = lambda value: html.escape(str(value), quote=True)
    ink, muted, forest, brand, border = "#282220", "#6b6560", "#304b39", "#8a5a2b", "#e8ddd0"
    font = "'DM Sans',Arial,sans-serif"
    heading_font = "Switzer,Arial,sans-serif"
    max_info = "288px" if image_url else "none"
    count_html = (
        f'<div style="font-family:{heading_font};font-weight:700;font-size:66px;'
        f'line-height:1;color:{forest};letter-spacing:-3px;margin:7px 0;">{esc(count)}</div>'
        if count else f'<p style="color:{muted};font-size:12px;margin:8px 0 4px;">Count not reported</p>'
    )
    locality_html = f'<br><span style="color:{muted};">{esc(locality)}</span>' if locality else ""
    coords_html = f'<p style="margin:5px 0 0;color:{muted};font-size:12px;line-height:1.4;">{esc(coords)}</p>' if coords else ""
    map_html = ""
    if image_url:
        map_html = (
            '<div class="ta-column" style="display:inline-block;vertical-align:middle;width:100%;'
            'max-width:260px;box-sizing:border-box;padding:12px 12px 12px 0;">'
            f'<img src="{esc(image_url)}" width="248" alt="Map of reported location" '
            'style="display:block;width:100%;max-width:100%;height:auto;border:0;border-radius:12px;">'
            '</div>'
        )
    prefs_html = (
        f'<p style="margin:0 0 7px;">Too many alerts? <a href="{esc(prefs)}" '
        f'style="color:{forest};text-decoration:underline;font-weight:600;">Switch to a daily recap</a>.</p>'
        if prefs else ""
    )
    text_parts = [headline]
    if not count:
        text_parts.append("Count not reported")
    text_parts.extend([f"Seen {when} at {location}"])
    if coords:
        text_parts.append(f"Coordinates: {coords}")
    text_parts.extend([f"{view_label}: {checklist_url}", ""])
    if prefs:
        text_parts.append(f"Prefer one daily recap? Change email frequency: {prefs}")
    text_parts.extend([f"Add another town: {add_town}", f"Unsubscribe: {unsub}", "", reply_line])
    html_body = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<style>@media only screen and (max-width:520px) {{
.ta-column {{max-width:100%!important;width:100%!important;padding:12px!important;}}
.ta-column img {{width:100%!important;}}
}}</style></head>
<body style="margin:0;padding:0;background:#faf6ef;color:{ink};font-family:{font};">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#faf6ef;">
<tr><td align="center" style="padding:18px 8px;">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:560px;margin:0 auto;">
<tr><td style="padding:8px 9px 15px;">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0"><tr>
<td style="text-align:left;color:{brand};font-size:14px;line-height:1.4;font-weight:700;letter-spacing:.08em;">{"🐺 COYOTE ALERT" if is_coyote else "🦃 TURKEY ALERT"}</td>
<td style="text-align:right;color:{muted};font-size:12px;line-height:1.4;">{esc(town)}</td>
</tr></table></td></tr>
<tr><td style="background:#fffdf8;border:1px solid {border};border-radius:20px;overflow:hidden;">
<div style="font-size:0;text-align:left;">
<div class="ta-column" style="display:inline-block;vertical-align:middle;width:100%;max-width:{max_info};box-sizing:border-box;padding:17px;font-size:14px;">
<div style="color:{forest};font-size:11px;font-weight:700;letter-spacing:.06em;">NEW SIGHTING</div>
{count_html}
<div style="font-family:{heading_font};font-size:26px;font-weight:700;line-height:1.12;letter-spacing:-.5px;color:{ink};">{esc(species)}</div>
<div style="font-size:15px;color:{muted};margin:4px 0 12px;">near {esc(town)}</div>
<div style="border-top:1px solid {border};padding-top:12px;">
<p style="font-size:13px;margin:0 0 9px;color:{ink};line-height:1.45;">Seen {esc(when)}</p>
<p style="font-size:14px;line-height:1.45;margin:0;color:{ink};overflow-wrap:anywhere;">{esc(place)}{locality_html}</p>
{coords_html}
</div></div>{map_html}</div>
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="border-top:1px solid {border};">
<tr><td style="padding:13px 14px;">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0"><tr>
<td align="center" bgcolor="{forest}" style="border-radius:999px;background:{forest};">
<a href="{esc(checklist_url)}" style="display:block;color:#fff;font-family:{font};font-size:16px;font-weight:700;line-height:22px;padding:13px 10px;text-decoration:none;border-radius:999px;">{esc(view_label)}</a>
</td></tr></table></td></tr></table>
</td></tr>
<tr><td style="padding:14px 10px;color:{muted};font-family:{font};font-size:13px;line-height:1.55;">
{prefs_html}
<p style="margin:0 0 12px;"><a href="{esc(add_town)}" style="color:{brand};text-decoration:underline;">Add another town</a> &middot; <a href="{esc(unsub)}" style="color:{brand};text-decoration:underline;">Unsubscribe</a></p>
<p style="margin:0;">{esc(reply_line)}</p>
</td></tr>
</table></td></tr></table></body></html>"""
    return {"from": from_email, "to": [to_email], "subject": subject,
            "text": "\n".join(text_parts), "html": html_body}


def build_recap_payload(to_email, from_email, app_url, entries):
    """One email and one numbered map, covering reports from the last 24 hours."""
    entries = sorted(entries, key=lambda e: e["obs"].get("obsDt") or "", reverse=True)
    count = len(entries)
    headline = f"{count} turkey sighting" + ("s" if count != 1 else "")
    subject = f"Turkey Alert daily recap: {headline}"
    text_parts = [headline, "Sightings reported in the last 24 hours near your towns.", ""]
    html_parts = [
        '<div style="max-width:560px;margin:auto;font-family:Arial,sans-serif;color:#282220;">',
        '<p style="color:#8a5a2b;font-size:13px;font-weight:bold;letter-spacing:.08em;">TURKEY ALERT · DAILY RECAP</p>',
        f'<h2 style="font-size:26px;margin:10px 0;">{headline}</h2>',
        '<p style="color:#6b6560;">Sightings in the last 24 hours.</p>',
    ]
    points = []
    for i, entry in enumerate(entries, 1):
        obs = entry["obs"]
        point = valid_coordinates(obs.get("lat"), obs.get("lng"))
        if point:
            points.append((i, *point))
    if points:
        image_url = hosted_recap_map_url(app_url, points)
        if image_url:
            html_parts.append(f'<img src="{html.escape(image_url, quote=True)}" alt="Map with numbered turkey sighting pins" '
                              'width="560" style="display:block;width:100%;max-width:560px;height:auto;border:0;border-radius:12px;margin:14px 0;">')
    if any(entry.get("date_only") for entry in entries):
        note = "Reports marked time unknown have a recorded date overlapping this window; the exact time is not available."
        text_parts += [note, ""]
        html_parts.append(f'<p style="font-size:13px;color:#6b6560;">{note}</p>')
    for i, entry in enumerate(entries, 1):
        obs = entry["obs"]
        towns = " · ".join(sorted(entry["towns"]))
        loc = str(obs.get("locName") or "Nearby")
        date = (obs.get("obsDt") or "")[:10]
        when = _format_seen(date) if date else "Recently"
        if entry.get("date_only"):
            when = f"{when} · time unknown"
        how_many = obs.get("howMany")
        title = ("1 Wild Turkey" if how_many == 1 else f"{how_many} Wild Turkeys") if how_many else "Wild Turkeys (count not reported)"
        is_inat = obs.get("source") == "inaturalist"
        sid = str(obs.get("subId") or "")
        if is_inat:
            source_url = "https://www.inaturalist.org/observations/" + urllib.parse.quote(sid.removeprefix("inat-"), safe="")
            source_label = "View on iNaturalist"
        else:
            source_url = "https://ebird.org/checklist/" + urllib.parse.quote(sid, safe="")
            source_label = "View on eBird"
        point = valid_coordinates(obs.get("lat"), obs.get("lng"))
        maps = directions_url(*point) if point else ""
        text_parts += [f"{i}. {title} — {loc}", f"{when} | Near {towns}", f"{source_label}: {source_url}"]
        if maps:
            text_parts.append(f"Directions: {maps}")
        else:
            text_parts.append("Public map coordinates unavailable")
        text_parts.append("")
        maps_html = f' · <a href="{html.escape(maps, quote=True)}">Directions</a>' if maps else ""
        pin = f'<span style="display:inline-block;background:#b5502a;color:#fff;border-radius:50%;width:25px;line-height:25px;text-align:center;margin-right:7px;">{i}</span>' if point else f'{i}. '
        html_parts.append(
            '<div style="border-bottom:1px solid #e8ddd0;padding:12px 0;">'
            f'{pin}<strong style="font-size:17px;">{html.escape(title)}</strong>'
            f'<p style="margin:6px 0;">{html.escape(loc)}</p>'
            f'<p style="font-size:13px;color:#6b6560;margin:6px 0;">{html.escape(str(when))} | Near {html.escape(towns)}</p>'
            f'<p style="font-size:14px;margin:10px 0 0;"><a href="{html.escape(source_url, quote=True)}">{source_label}</a>{maps_html}</p>'
            '</div>'
        )
    prefs = preferences_url(app_url, to_email)
    add = f"{app_url.rstrip('/')}/?email={urllib.parse.quote(to_email)}"
    unsub = f"{app_url.rstrip('/')}/unsubscribe?email={urllib.parse.quote(to_email)}"
    if prefs:
        text_parts.append(f"Prefer a notification for every sighting? Change email frequency: {prefs}")
        html_parts.append(f'<p>Prefer alerts as they happen? <a href="{html.escape(prefs, quote=True)}">Switch to every sighting</a>.</p>')
    text_parts += [f"Add another town: {add}", f"Unsubscribe: {unsub}", "", "Questions or a turkey story of your own? Just reply. - Dan"]
    html_parts.append(
        f'<p><a href="{html.escape(add, quote=True)}">Add another town</a> · '
        f'<a href="{html.escape(unsub, quote=True)}">Unsubscribe</a></p>'
        '<p>Questions or a turkey story of your own? Just reply. - Dan</p></div>'
    )
    return {"from": from_email, "to": [to_email], "subject": subject,
            "text": "\n".join(text_parts), "html": "\n".join(html_parts)}


def send_email(api_key, to_email, from_email, app_url, obs, town):
    return send_payload(api_key, build_email_payload(to_email, from_email, app_url, obs, town))


def send_payload(api_key, payload, idempotency_key=None):
    to_email = payload["to"][0]
    req = urllib.request.Request(
        RESEND_URL,
        data=json.dumps(payload).encode(),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            **({"Idempotency-Key": idempotency_key} if idempotency_key else {}),
            # Resend sits behind Cloudflare, which returns 403 error 1010
            # for Python-urllib's default User-Agent. Send a browser UA.
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        print(f"Resend send to {to_email} failed: HTTP {e.code} {e.reason}: {e.read().decode()[:300]}", file=sys.stderr)
        return None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        print(f"Resend send to {to_email} failed: {e}", file=sys.stderr)
        return None


def daily_recap_once():
    load_dotenv()
    api_key, resend_key = os.environ.get("EBIRD_API_KEY"), os.environ.get("RESEND_API_KEY")
    from_email, app_url = os.environ.get("FROM_EMAIL"), os.environ.get("APP_URL", "")
    if not (api_key and resend_key and from_email and app_url):
        return
    run_due(recap_path(STATE_FILE), load_subscribers,
            lambda lat, lng, radius, start, cutoff: fetch_recap_sightings(api_key, lat, lng, radius, start, cutoff),
            lambda email, entries: build_recap_payload(email, from_email, app_url, entries),
            lambda payload, key: send_payload(resend_key, payload, key))


def send_requested_recap_preview():
    """One operator-requested preview using the exact live recap renderer.

    A unique request id survives restarts; does not alter any subscriber,
    notification history, or regularly scheduled recap.
    """
    import hashlib
    from daily_recaps import collect_entries
    raw = os.environ.get("DAILY_RECAP_PREVIEW_REQUEST", "").strip()
    if not raw:
        return
    try:
        request = json.loads(raw)
        recipient, source, request_id = (request[k] for k in ("to", "source", "id"))
        if not all(isinstance(v, str) and EMAIL_RE.fullmatch(v) for v in (recipient, source)):
            raise ValueError("Invalid preview address")
        if not isinstance(request_id, str) or not request_id:
            raise ValueError("Missing preview ID")
        key = hashlib.sha256(raw.encode()).hexdigest()
        marker = os.path.join(os.path.dirname(os.path.abspath(STATE_FILE)), f".recap_preview_{key}.json")
        if os.path.exists(marker):
            return
        rows = [row for row in load_subscribers() if row["email"].lower() == source.lower()]
        if not rows:
            raise ValueError("Preview source subscriber missing")
        cutoff = datetime.now(timezone.utc)
        api_key, resend_key = os.environ["EBIRD_API_KEY"], os.environ["RESEND_API_KEY"]
        fetch = lambda lat, lng, radius, start, end: fetch_recap_sightings(api_key, lat, lng, radius, start, end)
        entries = collect_entries(rows, cutoff, fetch)
        historical = False
        if not entries:
            # A preview is explicitly requested even if the live schedule
            # would skip an empty day. Prefer real previous-day sightings.
            entries = collect_entries(rows, cutoff-timedelta(days=1), fetch)
            historical = bool(entries)
        payload = build_recap_payload(recipient, os.environ["FROM_EMAIL"], os.environ["APP_URL"], entries)
        payload["subject"] = "[TEST] " + payload["subject"]
        if historical:
            note = "Preview uses the previous 24-hour period because there are no recent sightings."
            payload["subject"] = "[TEST - Previous-day sightings] " + payload["subject"].removeprefix("[TEST] ")
            payload["text"] = note + "\n\n" + payload["text"].replace("in the last 24 hours", "in the previous 24-hour period")
            payload["html"] = payload["html"].replace("Sightings in the last 24 hours.", html.escape(note), 1)
        elif not entries:
            note = "No sightings in the last 24 hours. A regular recap would not send."
            payload["text"] = note + "\n\n" + payload["text"]
            payload["html"] = payload["html"].replace("Sightings in the last 24 hours.", html.escape(note), 1)
        result = send_payload(resend_key, payload, "recap-preview-" + key)
        if result and result.get("id"):
            atomic_json(marker, {"sent": True, "id": result["id"]})
            print(f"RECAP_PREVIEW SENT to={recipient} count={len(entries)} historical={historical} map={('<img ' in payload['html'])} resend_id={result['id']}", flush=True)
        else:
            print("RECAP_PREVIEW send failed", file=sys.stderr, flush=True)
    except Exception as exc:
        print(f"RECAP_PREVIEW error: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)


def daily_recap_loop():
    if os.environ.get("DAILY_RECAP_PREVIEW_REQUEST"):
        import threading
        threading.Thread(target=send_requested_recap_preview, daemon=True).start()
    run_scheduler(daily_recap_once)


def main():
    load_dotenv()
    map_png.cache_clear()
    dry_run = "--dry-run" in sys.argv
    seed = "--seed" in sys.argv

    if "--test" in sys.argv:
        # No keys, no API calls: render the exact email a real sighting
        # would send, using the last known Fulton County sighting.
        from_email = os.environ.get("FROM_EMAIL", "dan@danstaub.com")
        app_url = os.environ.get("APP_URL", "https://turkeyalert.com")
        subscribers = load_subscribers()
        recipients = subscribers or [{"email": "test@example.com", "town": "Roswell, GA"}]
        sample = {
            "howMany": 1, "locName": "Cottages of Roswell",
            "obsDt": "2026-11-17 07:00", "lat": 34.0232, "lng": -84.3616,
            "subId": "S411265952",
        }
        for s in recipients:
            town = s.get("town", "Roswell, GA")
            to_email = s["email"]
            # The offline test intentionally omits a live map but renders all
            # of the real alert text and links without contacting any provider.
            payload = build_email_payload(to_email, from_email, app_url,
                                          dict(sample, lat=None, lng=None), town)
            print(f"--- TEST EMAIL to {to_email} ({town}) ---")
            print(f"From: {payload['from']}\nSubject: {payload['subject']}\n")
            print(payload["text"])
            print("--- end, nothing sent ---")
        return

    ebird_key = os.environ.get("EBIRD_API_KEY")
    resend_key = os.environ.get("RESEND_API_KEY")
    from_email = os.environ.get("FROM_EMAIL")
    app_url = os.environ.get("APP_URL", "")
    missing = [n for n, v in [("EBIRD_API_KEY", ebird_key), ("RESEND_API_KEY", resend_key),
                              ("FROM_EMAIL", from_email)] if not v]
    if missing:
        print(f"Missing required env vars: {', '.join(missing)} (see .env.example)", file=sys.stderr)
        sys.exit(1)

    subscribers = load_subscribers()
    if not subscribers:
        print("No subscribers yet in subscribers.json, nothing to check.")
        return

    def current_frequency(email):
        return frequency_for(load_subscribers(), email)

    # Group by location so one eBird call covers everyone in the same town
    groups = defaultdict(list)
    for s in subscribers:
        groups[(round(s["lat"], 4), round(s["lng"], 4), s["dist_km"])].append(s)

    seen, seeded_towns = load_state()
    recent_alerts = _prune_recent_alerts(load_recent_alerts())
    total_new = 0
    for i, ((lat, lng, dist_km), group) in enumerate(groups.items()):
        if i:
            # eBird guideline is about 1 request per second max.
            time.sleep(1)
        town = group[0]["town"]
        if any(s["email"] in RADIUS_LOCKED_EMAILS for s in group):
            expanded = False
        else:
            dist_km, expanded = effective_radius_km(lat, lng, dist_km)
        obs_list = fetch_all_sightings(ebird_key, lat, lng, dist_km)
        # First iNaturalist check for an existing town: its last 7 days are
        # backlog, not news. Seed them silently, alert from here on.
        if f"{lat},{lng}:inat-seeded" not in seen:
            for o in obs_list:
                if o.get("source") == "inaturalist" and o.get("subId"):
                    seen.add(f"{lat},{lng}:{o['subId']}")
            seen.add(f"{lat},{lng}:inat-seeded")
        if expanded and not dry_run:
            persist_widened_radius(lat, lng, dist_km)
        if expanded and f"{lat},{lng}" in seeded_towns:
            for o in obs_list:
                if o.get("subId"):
                    seen.add(f"{lat},{lng}:{o['subId']}")
            print(f"{town}: radius widened to {dist_km} km, seeded {len(obs_list)} current sighting(s), sent nothing.")
            continue
        new = [o for o in obs_list if f"{lat},{lng}:{o.get('subId')}" not in seen]
        if seed:
            for o in obs_list:
                if o.get("subId"):
                    seen.add(f"{lat},{lng}:{o['subId']}")
            seeded_towns.add(f"{lat},{lng}")
            print(f"Seeded {town}: marked {len(obs_list)} current sighting(s) as seen.")
            continue
        # New town backstop: if this location has never been seeded,
        # everything in the last 7 days is backlog, not a new sighting.
        # Mark it seen and send nothing, so a new subscriber does not
        # get a dump of days-old sightings minutes after signing up.
        # Seeding is recorded even when obs_list is empty, so the next
        # poll does not swallow the town's first real sighting.
        if f"{lat},{lng}" not in seeded_towns:
            for o in obs_list:
                if o.get("subId"):
                    seen.add(f"{lat},{lng}:{o['subId']}")
            seeded_towns.add(f"{lat},{lng}")
            print(f"{town}: first check for this town, marked {len(obs_list)} current sighting(s) as seen, sent nothing.")
            continue
        if not new:
            print(f"{town}: no new sightings ({len(obs_list)} recent).")
            continue
        total_new += len(new)
        # Earliest first, so the first report of a flock is the one
        # that alerts and later near-duplicates are the ones suppressed.
        new.sort(key=lambda o: o.get("obsDt") or "")
        for obs in new:
            if is_near_duplicate(f"{lat},{lng}", obs, recent_alerts):
                print(f"{town}: suppressed near-duplicate {obs.get('howMany')} turkey(s) at "
                      f"{obs.get('locName')} on {obs.get('obsDt')} ({obs.get('subId')}).")
                if obs.get("subId"):
                    seen.add(f"{lat},{lng}:{obs['subId']}")
                continue
            recent_alerts.append(_alert_anchor(f"{lat},{lng}", obs))
            for s in group:
                if dry_run:
                    print(f"[dry run] Would email {s['email']} ({town}): {obs.get('howMany')} turkey(s) at "
                          f"{obs.get('locName')} on {obs.get('obsDt')} ({obs.get('subId')})")
                else:
                    # Re-read preferences, so an opt-in/change during a long scan
                    # takes effect for any subsequent sightings.
                    with DATA_LOCK:
                        mode = current_frequency(s["email"])
                    if mode != "instant":
                        continue
                    result = send_email(resend_key, s["email"], from_email, app_url, obs, town)
                    if result:
                        print(f"Emailed {s['email']} ({town}): {obs.get('howMany')} turkey(s) at "
                              f"{obs.get('locName')} on {obs.get('obsDt')}. Resend id: {result.get('id')}")
            if obs.get("subId"):
                seen.add(f"{lat},{lng}:{obs['subId']}")
    enabled = coyote_alert_emails()
    if enabled:
        for (lat, lng, dist_km), group in groups.items():
            recipients = [s for s in group if s["email"] in enabled]
            if not recipients:
                continue
            town = group[0]["town"]
            coyotes = fetch_coyotes(lat, lng, dist_km)
            if f"{lat},{lng}:coyote-seeded" not in seen:
                for o in coyotes:
                    if o.get("subId"):
                        seen.add(f"{lat},{lng}:coyote:{o['subId']}")
                seen.add(f"{lat},{lng}:coyote-seeded")
                print(f"{town}: coyote alerts seeded, marked {len(coyotes)} current sighting(s) as seen, sent nothing.")
                continue
            coyotes.sort(key=lambda o: o.get("obsDt") or "")
            for obs in coyotes:
                key = f"{lat},{lng}:coyote:{obs.get('subId')}"
                if key in seen:
                    continue
                if is_near_duplicate(f"{lat},{lng}", obs, recent_alerts):
                    print(f"{town}: suppressed near-duplicate coyote at {obs.get('locName')} on {obs.get('obsDt')}.")
                    seen.add(key)
                    continue
                recent_alerts.append(_alert_anchor(f"{lat},{lng}", obs))
                for s in recipients:
                    if dry_run:
                        print(f"[dry run] Would email {s['email']} ({town}): coyote at {obs.get('locName')} on {obs.get('obsDt')}")
                    else:
                        with DATA_LOCK:
                            mode = current_frequency(s["email"])
                        if mode != "instant":
                            continue
                        result = send_email(resend_key, s["email"], from_email, app_url, obs, town)
                        if result:
                            print(f"Emailed {s['email']} ({town}): coyote at {obs.get('locName')} on {obs.get('obsDt')}. Resend id: {result.get('id')}")
                seen.add(key)
    if not dry_run:
        save_state(seen, seeded_towns, recent_alerts)
    if seed:
        print("Seeded, sent nothing.")
    elif total_new == 0:
        print("No new sightings in any town.")


if __name__ == "__main__":
    if not any(flag in sys.argv for flag in ("--dry-run", "--seed", "--test")):
        daily_recap_once()
    main()
