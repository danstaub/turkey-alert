#!/usr/bin/env python3
"""
Turkey alert signup page - stdlib only, no dependencies.

Serves a signup form at / and stores emails in subscribers.json.
One email can sign up for multiple towns: each signup is one row
(email, town), so the same address gets alerts for every town it
picked. Signing up again with the same email adds a town, it never
replaces the ones already on file.

  GET  /                        signup form (town dropdown + custom town)
  POST /subscribe               fields: email, town, custom_town, zip_code
  GET  /unsubscribe?email=...   removes an email, shows confirmation

Towns: a preset list of Georgia towns with hardcoded coordinates for
one-tap signup. Any other town can be typed in; it is geocoded via
Nominatim (OpenStreetMap, free, no key) and stored with its lat/lng.

Run:  python3 server.py            (http://localhost:8000)
      PORT=8000 python3 server.py
"""

import base64
import json
import os
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from alert_maps import read_hosted_map
from alert_preferences import (DATA_LOCK, FREQUENCIES, atomic_json, clear_recap,
                               frequency_for, preferences_url, recap_path, valid_token)

BASE = os.path.dirname(os.path.abspath(__file__))
SUBSCRIBERS_FILE = os.environ.get("SUBSCRIBERS_FILE", os.path.join(BASE, "subscribers.json"))
PORT = int(os.environ.get("PORT", "8000"))
ADMIN_KEY = os.environ.get("ADMIN_KEY", "")
EVENTS_FILE = os.environ.get("EVENTS_FILE", os.path.join(os.path.dirname(os.path.abspath(SUBSCRIBERS_FILE)), "events.json"))
ALLOWED_EVENTS = {
    "signup_started", "signup_submitted", "signup_completed",
    "signup_already_in", "town_page_viewed", "blog_post_viewed",
    "sighting_clicked", "popup_clicked", "outbound_clicked",
    "exit_modal_shown", "exit_modal_dismissed", "exit_modal_converted",
}
_EVENTS_LOCK = threading.Lock()
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
ZIP_RE = re.compile(r"^(\d{5})(?:-\d{4})?$")

# Email footer: keep it short and friendly, not the full legal wording.
# This still credits eBird.org as the source, and turns it into a nudge:
# post your own sightings on eBird, that's what makes these alerts happen.
EBIRD_ATTRIBUTION_TEXT = (
    "Seen a turkey yourself? Post it on eBird, that's what makes the next alert happen.\n"
    "Sightings from eBird.org\n"
)
# Full eBird attribution, shown on the About page. eBird API Terms of Use,
# Section 3, ask for eBird.org to be credited wherever the data is used or
# displayed, with a link back to eBird.org where possible.
EBIRD_ATTRIBUTION_HTML = (
    '<p class="attribution">Sightings come from '
    '<a href="https://ebird.org">eBird</a>, run by the Cornell Lab of '
    'Ornithology, and from <a href="https://www.inaturalist.org">iNaturalist</a>, '
    "where everyday naturalists share what they spot. "
    "Turkey Alert is not endorsed by either.</p>"
)

# FAQ schema for search engines, same questions and answers as the
# Questions section on the page. Keep the two in sync.
FAQ_JSONLD = """<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {"@type": "Question", "name": "How can I find wild turkeys near me?", "acceptedAnswer": {"@type": "Answer", "text": "Wild turkeys are reported by birders on eBird and iNaturalist. Leave your email on Turkey Alert and it will email you when one is reported near your town."}},
    {"@type": "Question", "name": "How do I get notified when a wild turkey is spotted near me?", "acceptedAnswer": {"@type": "Answer", "text": "Sign up with your email and pick your town or enter your ZIP code. Turkey Alert checks eBird and iNaturalist for new Wild Turkey sightings near you. Choose an alert for every sighting or one daily recap when there are new reports."}},
    {"@type": "Question", "name": "When are wild turkeys most active?", "acceptedAnswer": {"@type": "Answer", "text": "Early morning and late afternoon, when they come down from their roost trees to feed in fields and open woods. Midday they are harder to spot."}},
    {"@type": "Question", "name": "Do wild turkeys stay in the same area?", "acceptedAnswer": {"@type": "Answer", "text": "Not really. A flock roams between roost trees and feeding spots, so a sighting is a snapshot of where they were, not where they live."}},
    {"@type": "Question", "name": "Why haven't I gotten a turkey alert yet?", "acceptedAnswer": {"@type": "Answer", "text": "Turkeys are rare, and alerts only come from sightings people post on eBird and iNaturalist near your town. Most weeks there is nothing to report."}},
    {"@type": "Question", "name": "Can I get alerts for more than one town?", "acceptedAnswer": {"@type": "Answer", "text": "Yes. Sign up again with the same email and pick another town. Add as many towns as you want to your account."}},
    {"@type": "Question", "name": "Is Turkey Alert free?", "acceptedAnswer": {"@type": "Answer", "text": "Yes, free."}},
    {"@type": "Question", "name": "How do I stop the alerts?", "acceptedAnswer": {"@type": "Answer", "text": "Every alert email has an unsubscribe link. It takes you off every town at once."}}
  ]
}
</script>"""

# Visible generic FAQ, same questions and answers as FAQ_JSONLD above.
# Keep the two in sync. Town pages can hide this block.
GENERIC_FAQ_HTML = """<details>
<summary>How can I find wild turkeys near me?</summary>
<p>Wild turkeys are reported by birders on eBird and iNaturalist. Leave your email above and Turkey Alert will email you when one is reported near your town.</p>
</details>
<details>
<summary>How do I get notified when a wild turkey is spotted near me?</summary>
<p>Sign up with your email and pick your town or enter your ZIP code. Turkey Alert checks eBird and iNaturalist for new Wild Turkey sightings near you. Choose an alert for every sighting or one daily recap when there are new reports.</p>
</details>
<details>
<summary>When are wild turkeys most active?</summary>
<p>Early morning and late afternoon, when they come down from their roost trees to feed in fields and open woods. Midday they are harder to spot.</p>
</details>
<details>
<summary>Do wild turkeys stay in the same area?</summary>
<p>Not really. A flock roams between roost trees and feeding spots, so a sighting is a snapshot of where they were, not where they live.</p>
</details>
<details>
<summary>Why haven't I gotten a turkey alert yet?</summary>
<p>Turkeys are rare, and alerts only come from sightings people post on eBird and iNaturalist near your town. Most weeks there is nothing to report.</p>
</details>
<details>
<summary>Can I get alerts for more than one town?</summary>
<p>Yes. Sign up again with the same email and pick another town. Add as many towns as you want to your account.</p>
</details>
<details>
<summary>Is Turkey Alert free?</summary>
<p>Yes, free.</p>
</details>
<details>
<summary>How do I stop the alerts?</summary>
<p>Every alert email has an unsubscribe link. It takes you off every town at once.</p>
</details>
"""

# Preset towns: name -> (lat, lng). Roswell is the default.
TOWNS = {
    "Roswell, GA": (34.0232, -84.3616),
    "Alpharetta, GA": (34.0754, -84.2941),
    "Marietta, GA": (33.9526, -84.5499),
    "Sandy Springs, GA": (33.9304, -84.3733),
    "Atlanta, GA": (33.7490, -84.3880),
    "Decatur, GA": (33.7748, -84.2963),
    "Athens, GA": (33.9519, -83.3576),
    "Savannah, GA": (32.0809, -81.0912),
    "Augusta, GA": (33.4735, -82.0105),
    "Columbus, GA": (32.4609, -84.9877),
    "Macon, GA": (32.8407, -83.6324),
    "Gainesville, GA": (34.2979, -83.8247),
    "Charlotte, NC": (35.2271, -80.8431),
    "Columbia, SC": (34.0008, -81.0352),
    "Cambridge, MA": (42.3656347, -71.1040018),
    "Staten Island, NY": (40.5834557, -74.1496048),
    "Rochester, NY": (43.1572850, -77.6152140),
    "Winthrop Harbor, IL": (42.4789340, -87.8238485),
    "Evanston, IL": (42.0470043, -87.6846053),
    "Beverly, Chicago, IL": (41.7181532, -87.6717674),
    "South Holland, IL": (41.6008681, -87.6069894),
    "Bull Valley, IL": (42.3205773, -88.3550887),
    "Pittsburgh, PA": (40.4406968, -80.0025666),
    "Minneapolis, MN": (44.9772995, -93.2654692),
    "Toms River, NJ": (39.9528389, -74.1967410),
    "Ava, MO": (36.9519236, -92.6600096),
    "Springfield, MO": (37.2081729, -93.2922715),
    "Custer, SD": (43.7666510, -103.5988060),
    "Kerrville, TX": (30.0484690, -99.1399464),
    "Ocala, FL": (29.1871986, -82.1400923),
    "Kane, PA": (41.6628394, -78.8111427),
    "Emporia, KS": (38.4040054, -96.1816230),
    "Talladega, AL": (33.4332833, -86.0986310),
    "Black River Falls, WI": (44.2952152, -90.8484137),
    "Louisville, KY": (38.25489, -85.76666),
    "Fort Collins, CO": (40.5853, -105.0844),
    "Madison, WI": (43.0747, -89.3842),
    "Ann Arbor, MI": (42.2808, -83.743),
    "Salt Lake City, UT": (40.7608, -111.891),
    "Portland, ME": (43.6591, -70.2568),
    "Columbus, OH": (39.9612, -82.9988),
    "Eugene, OR": (44.0521, -123.0868),
    "Knoxville, TN": (35.9606, -83.9207),
    "Burlington, VT": (44.4759, -73.2121),
    "Bloomington, IN": (39.1653, -86.5264),
    "Boise, ID": (43.615, -116.2023),
    "Charlottesville, VA": (38.0293, -78.4767),
    "Arvada, CO": (39.8028, -105.0875),
}
DEFAULT_TOWN = "Roswell, GA"


def load_subscribers():
    try:
        with open(SUBSCRIBERS_FILE) as f:
            data = json.load(f)
        return data if isinstance(data, list) else data.get("subscribers", [])
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def save_subscribers(subs):
    atomic_json(SUBSCRIBERS_FILE, subs)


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


def send_welcome_email(email, town_name, dist_km=40, frequency="instant"):
    """Welcome email on signup, via Resend. Returns True if sent.

    Never blocks signup: if keys are missing or Resend fails, log it
    and let the signup page still confirm.
    """
    load_dotenv()
    api_key = os.environ.get("RESEND_API_KEY")
    from_email = os.environ.get("FROM_EMAIL")
    if not api_key or not from_email:
        print("Welcome email skipped: RESEND_API_KEY or FROM_EMAIL not set.", file=sys.stderr)
        return False
    prefs = preferences_url(os.environ.get("APP_URL", "https://turkeyalert.com"), email)
    frequency_text = (
        f"You will get one daily recap at 5 PM local time covering Wild Turkey sightings from the last 24 hours near {town_name}, when there is something to report."
        if frequency == "daily" else
        f"You will get an email whenever a Wild Turkey is reported on eBird or iNaturalist near {town_name}."
    )
    payload = {
        "from": from_email,
        "to": [email],
        "subject": f"You're in, Turkey Alert is on for {town_name}",
        "text": (
            f"You're all set for Turkey Alert.\n\n"
            f"{frequency_text}"
            + ("\n\nReports near you are sparse, so we widened your radius so you still hear about turkeys."
               if dist_km > 40 else "")
            + "\n\n"
            f"Turkeys are rare in most towns, so expect silence most weeks, "
            f"not spam.\n\n"
            + (f"Change email frequency (every sighting or daily recap): {prefs}\n\n" if prefs else "")
            + f"{EBIRD_ATTRIBUTION_TEXT}"
            f"\nQuestions or a turkey story of your own? Just reply to this email, "
            f"I read every one. - Dan\n"
        ),
    }
    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=json.dumps(payload).encode(),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            # Resend sits behind Cloudflare, which returns 403 error 1010
            # for Python-urllib's default User-Agent. Send a browser UA.
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            result = json.load(resp)
        print(f"Welcome email sent to {email} ({town_name}). Resend id: {result.get('id')}", file=sys.stderr)
        return True
    except urllib.error.HTTPError as e:
        print(f"Welcome email to {email} failed: HTTP {e.code} {e.reason}: {e.read().decode()[:300]}", file=sys.stderr)
        return False
    except Exception as e:
        print(f"Welcome email to {email} failed: {e}", file=sys.stderr)
        return False


def sync_resend_contact(email, unsubscribed=False):
    """Mirror a subscriber into Resend Audience contacts, so Dan can see
    the list (and send a monthly newsletter) from Resend. Best effort,
    background thread, never blocks signup or unsubscribe."""
    def _sync():
        load_dotenv()
        api_key = os.environ.get("RESEND_CONTACTS_API_KEY") or os.environ.get("RESEND_API_KEY")
        if not api_key:
            return
        payload = {"email": email, "unsubscribed": unsubscribed}
        req = urllib.request.Request(
            "https://api.resend.com/contacts",
            data=json.dumps(payload).encode(),
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                result = json.load(resp)
                if result.get("id"):
                    print(f"Resend contact sync accepted for {email}: contact id {result['id']}", file=sys.stderr, flush=True)
        except Exception as e:
            print(f"Resend contact sync failed for {email}: {e}", file=sys.stderr)
    thread = threading.Thread(target=_sync, daemon=True)
    thread.start()
    return thread


def choose_radius(lat, lng):
    """Adaptive alert radius in km, 40 unless reporting nearby is sparse.
    Best effort: any failure keeps the standard 40 km."""
    try:
        import turkey_alert
        return turkey_alert.choose_radius_km(lat, lng)
    except BaseException as e:
        print(f"Radius choice skipped: {e}", file=sys.stderr)
        return 40


def seed_town(lat, lng, dist_km=40):
    """Seed a new or changed town at signup, so the next poll does not
    email days-old sightings. Best effort only, never blocks signup:
    turkey_alert.seed_location never raises, and the poller's per-group
    seed is the backstop if this fails."""
    try:
        import turkey_alert
    except ImportError as e:
        print(f"Town seed skipped: cannot import turkey_alert: {e}", file=sys.stderr)
        return
    def _seed():
        try:
            turkey_alert.seed_location(lat, lng, dist_km)
        except BaseException as e:
            print(f"Town seed failed for {lat},{lng}: {e}", file=sys.stderr)
    # Background: a wide rural radius queries a ring of eBird points,
    # which should not hold up the signup response.
    threading.Thread(target=_seed, daemon=True).start()


def geocode_town(query):
    """Free geocode via Nominatim. Returns (display_name, lat, lng) or None.

    Nominatim's free-text search ranks a county above the town of the
    same name ("Madison, GA" returned Madison County, near Athens, not
    the town of Madison in Morgan County), so try a structured
    city/state lookup first, then free-text, and in either case prefer
    a result that is not a county.
    """
    parts = [p.strip() for p in query.split(",")]
    attempts = []
    if len(parts) >= 2:
        attempts.append({"city": parts[0], "state": parts[1],
                         "country": "USA", "format": "json", "limit": 5})
    attempts.append({"q": query, "format": "json", "limit": 5,
                     "countrycodes": "us"})
    for params in attempts:
        url = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"User-Agent": "turkey-alert/1.0 (danstaub.com)"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                results = json.load(resp)
        except (urllib.error.URLError, urllib.error.HTTPError):
            continue
        if not results:
            continue
        not_county = [r for r in results
                      if "County" not in r.get("display_name", "")]
        r = (not_county or results)[0]
        return (r.get("display_name", query), float(r["lat"]), float(r["lon"]))
    return None


def geocode_zip(zip_code):
    """Free ZIP lookup via Nominatim. Returns (display_name, lat, lng) or None.

    zip_code is 5 digits. The display name is built from the address
    details ("Roswell, GA") rather than Nominatim's long display name
    ("30075, Roswell, Fulton County, Georgia, United States"), so alert
    emails read like the town signups do.
    """
    params = {"postalcode": zip_code, "country": "USA", "format": "json",
              "addressdetails": 1, "limit": 5}
    url = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "turkey-alert/1.0 (danstaub.com)"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            results = json.load(resp)
    except (urllib.error.URLError, urllib.error.HTTPError):
        return None
    if not results:
        return None
    r = results[0]
    addr = r.get("address", {})
    city = (addr.get("city") or addr.get("town") or addr.get("village")
            or addr.get("hamlet") or addr.get("municipality") or "")
    iso = addr.get("ISO3166-2-lvl4", "")
    state = iso.split("-", 1)[1] if iso.startswith("US-") else addr.get("state", "")
    name = f"{city}, {state}" if city and state else (city or r.get("display_name", zip_code))
    return (name, float(r["lat"]), float(r["lon"]))


def town_options(selected):
    out = []
    for name in TOWNS:
        sel = " selected" if name == selected else ""
        out.append(f'<option value="{name}"{sel}>{name}</option>')
    return "\n".join(out)



def load_events():
    try:
        with open(EVENTS_FILE) as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def record_event(name, metadata, referrer=""):
    if name not in ALLOWED_EVENTS:
        return False
    clean = {}
    if isinstance(metadata, dict):
        for k, v in list(metadata.items())[:10]:
            key = re.sub(r"[^a-z0-9_]", "_", str(k).lower())[:40]
            if key in ("email", "name", "phone"):
                continue
            clean[key] = str(v)[:120]
    ref_host = ""
    try:
        ref_host = urllib.parse.urlparse(referrer).netloc[:120]
    except Exception:
        pass
    from datetime import datetime, timezone
    row = {"event": name, "metadata": clean, "referrer_host": ref_host,
           "at": datetime.now(timezone.utc).isoformat()}
    with _EVENTS_LOCK:
        events = load_events()
        events.append(row)
        events = events[-20000:]
        tmp = EVENTS_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(events, f)
        os.replace(tmp, EVENTS_FILE)
    return True


def admin_page(subs):
    """Pro admin dashboard: KPIs, funnel, daily bars, top lists, recent
    events, subscribers by town. Mobile-first, no JS, no external assets.
    /admin?key=... checked against ADMIN_KEY."""
    import html
    from collections import Counter
    from datetime import datetime, timezone, timedelta
    events = load_events()
    now = datetime.now(timezone.utc)
    def parse(e):
        try:
            return datetime.fromisoformat(e.get("at", ""))
        except ValueError:
            return None
    def recent(days):
        cutoff = now - timedelta(days=days)
        return [e for e in events if (parse(e) or now) >= cutoff]
    last7, last30 = recent(7), recent(30)
    c7, c30 = Counter(e.get("event", "?") for e in last7), Counter(e.get("event", "?") for e in last30)
    towns = {}
    for sub in subs:
        towns.setdefault(sub.get("town", "?"), []).append(sub)
    people = len({sub.get("email", "") for sub in subs})
    started = c30.get("signup_started", 0)
    completed = c30.get("signup_completed", 0)
    conv = f"{round(100 * completed / started)}%" if started else "n/a"
    def kpi(label, value, sub=""):
        return (f"<div class='kpi'><div class='kpi-v'>{value}</div>"
                f"<div class='kpi-l'>{label}</div>"
                + (f"<div class='kpi-s'>{sub}</div>" if sub else "") + "</div>")
    kpis = "".join([
        kpi("Subscribers", people, f"{len(subs)} town signups"),
        kpi("Towns", len(towns)),
        kpi("Signups, 7d", c7.get("signup_completed", 0), f"{completed} in 30d"),
        kpi("Conversion, 30d", conv, f"{started} started"),
    ])
    funnel_rows = []
    steps = [("Started signup", "signup_started"), ("Submitted", "signup_submitted"),
             ("Completed", "signup_completed"), ("Already in", "signup_already_in")]
    top = max([c30.get(k, 0) for _, k in steps] + [1])
    for label, key in steps:
        v = c30.get(key, 0)
        funnel_rows.append(
            f"<div class='bar-row'><span class='bar-l'>{label}</span>"
            f"<span class='bar-track'><span class='bar-fill' style='width:{round(100*v/top)}%'></span></span>"
            f"<strong>{v}</strong></div>")
    days = [(now - timedelta(days=i)).date() for i in range(13, -1, -1)]
    per_day = Counter()
    per_day_signups = Counter()
    for e in events:
        at = parse(e)
        if at and at.date() in days:
            per_day[at.date()] += 1
            if e.get("event") == "signup_completed":
                per_day_signups[at.date()] += 1
    peak = max([per_day[d] for d in days] + [1])
    chart = "".join(
        f"<div class='col' title='{d.isoformat()}: {per_day[d]} events, {per_day_signups[d]} signups'>"
        f"<div class='col-bar' style='height:{max(3, round(64*per_day[d]/peak))}px'></div>"
        f"<div class='col-l'>{d.strftime('%a')[0]}</div></div>" for d in days)
    def top_list(title, counter, empty="None yet."):
        if not counter:
            body = f"<p class='muted'>{empty}</p>"
        else:
            mx = counter.most_common(1)[0][1]
            body = "".join(
                f"<div class='bar-row'><span class='bar-l wide'>{html.escape(str(k))}</span>"
                f"<span class='bar-track'><span class='bar-fill alt' style='width:{round(100*v/mx)}%'></span></span>"
                f"<strong>{v}</strong></div>" for k, v in counter.most_common(10))
        return f"<section class='card'><h2>{title}</h2>{body}</section>"
    signup_towns = Counter(e.get("metadata", {}).get("town", "?") for e in last30 if e.get("event") == "signup_completed")
    referrers = Counter(e.get("referrer_host") or "(direct)" for e in last30 if e.get("event") == "signup_completed")
    town_views = Counter(e.get("metadata", {}).get("town", "?") for e in last30 if e.get("event") == "town_page_viewed")
    outbound = Counter(e.get("metadata", {}).get("destination", "?") for e in last30 if e.get("event") == "outbound_clicked")
    recent_rows = []
    for e in list(reversed(events))[:15]:
        at = parse(e)
        when = at.strftime("%b %d %H:%M") if at else ""
        meta = e.get("metadata", {})
        detail = meta.get("town") or meta.get("post") or meta.get("destination") or meta.get("path") or ""
        recent_rows.append(
            f"<li><span class='ev'>{html.escape(e.get('event','?'))}</span> "
            f"{html.escape(str(detail))} <span class='when'>{when} UTC</span></li>")
    sub_sections = []
    for town in sorted(towns):
        members = sorted(towns[town], key=lambda x: x.get("email", ""))
        lis = "".join(
            f"<li>{html.escape(m.get('email',''))}"
            + (f" <span class='when'>{html.escape(m.get('subscribed_at','')[:10])}</span>" if m.get("subscribed_at") else "")
            + "</li>" for m in members)
        sub_sections.append(f"<details><summary>{html.escape(town)} ({len(members)})</summary><ul>{lis}</ul></details>")
    return f"""<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Turkey Alert admin</title>
<link rel="icon" href="data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 100 100%22><text y=%22.9em%22 font-size=%2290%22>🦃</text></svg>">
<style>
* {{ box-sizing: border-box; }}
body {{ font-family: 'DM Sans', system-ui, sans-serif; color: #282220; background: #faf6ef; margin: 0; padding: 20px 14px 48px; }}
.wrap {{ max-width: 860px; margin: 0 auto; }}
h1 {{ font-size: 26px; margin: 4px 0 2px; }} h2 {{ font-size: 17px; margin: 0 0 12px; }}
.muted, .when {{ color: #6b6560; font-size: 14px; }}
.kpis {{ display: grid; grid-template-columns: repeat(2, 1fr); gap: 10px; margin: 16px 0; }}
@media (min-width: 640px) {{ .kpis {{ grid-template-columns: repeat(4, 1fr); }} }}
.kpi {{ background: #fffdf8; border: 1px solid #e8ddd0; border-radius: 16px; padding: 16px; }}
.kpi-v {{ font-size: 32px; font-weight: 800; line-height: 1.1; }}
.kpi-l {{ font-size: 13px; text-transform: uppercase; letter-spacing: .04em; color: #6b6560; margin-top: 4px; }}
.kpi-s {{ font-size: 13px; color: #6b6560; }}
.grid {{ display: grid; grid-template-columns: 1fr; gap: 10px; }}
@media (min-width: 640px) {{ .grid {{ grid-template-columns: 1fr 1fr; }} }}
.card {{ background: #fffdf8; border: 1px solid #e8ddd0; border-radius: 16px; padding: 18px; margin-bottom: 10px; }}
.bar-row {{ display: flex; align-items: center; gap: 10px; margin: 8px 0; font-size: 15px; }}
.bar-l {{ width: 118px; flex: none; }} .bar-l.wide {{ width: 150px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
.bar-track {{ flex: 1; height: 12px; background: #f0e6d8; border-radius: 99px; overflow: hidden; }}
.bar-fill {{ display: block; height: 100%; background: #b5502a; border-radius: 99px; min-width: 2px; }}
.bar-fill.alt {{ background: #5b7a4e; }}
.chart {{ display: flex; align-items: flex-end; gap: 4px; height: 92px; }}
.col {{ flex: 1; display: flex; flex-direction: column; align-items: center; justify-content: flex-end; gap: 4px; }}
.col-bar {{ width: 100%; max-width: 28px; background: #b5502a; border-radius: 6px 6px 0 0; }}
.col-l {{ font-size: 11px; color: #6b6560; }}
ul {{ margin: 0; padding-left: 18px; }} li {{ margin: 5px 0; font-size: 15px; overflow-wrap: anywhere; }}
.ev {{ font-weight: 700; }}
details {{ padding: 10px 0; border-bottom: 1px solid #f0e6d8; }}
summary {{ cursor: pointer; font-weight: 700; font-size: 16px; }}
</style></head>
<body><div class="wrap">
<h1>🦃 Turkey Alert</h1>
<p class="muted">Admin dashboard · {len(last7)} events in 7 days · {len(last30)} in 30 days</p>
<div class="kpis">{kpis}</div>
<section class="card"><h2>Signup funnel, 30 days</h2>{''.join(funnel_rows)}</section>
<section class="card"><h2>Events per day, last 14 days</h2><div class="chart">{chart}</div></section>
<div class="grid">
{top_list("Signups by town, 30d", signup_towns, "No signups tracked yet.")}
{top_list("Signup referrers, 30d", referrers, "No signups tracked yet.")}
{top_list("Town page views, 30d", town_views)}
{top_list("Outbound clicks, 30d", outbound)}
</div>
<section class="card"><h2>Recent events</h2>
{f"<ul>{''.join(recent_rows)}</ul>" if recent_rows else "<p class='muted'>No events yet.</p>"}</section>
<section class="card"><h2>Subscribers by town</h2>
{''.join(sub_sections) if sub_sections else "<p class='muted'>No signups yet.</p>"}</section>
</div></body></html>"""


def _render_faq_item(item):
    """One town FAQ <details> block. item is (question, answer) or
    (question, answer, sources) where sources is [(label, url), ...].
    Markers like [1] in the answer render as superscript footnote
    numbers, and the sources render as a small numbered Sources list
    under the answer, academic style. Items without sources render
    exactly as before."""
    import html
    q, a = item[0], item[1]
    sources = item[2] if len(item) > 2 else []
    a_html = re.sub(r"\[(\d+)\]", r"<sup>\1</sup>", html.escape(a))
    src_html = ""
    if sources:
        lis = "".join(
            f'<li><a href="{html.escape(url)}" target="_blank" rel="noopener">'
            f"{html.escape(label)}</a></li>"
            for label, url in sources
        )
        src_html = f'<div class="sources"><p>Sources</p><ol>{lis}</ol></div>'
    return (
        f"<details>\n<summary>{html.escape(q)}</summary>\n"
        f"<p>{a_html}</p>\n{src_html}</details>\n"
    )


ANALYTICS_JS = r"""<script>window.sa_event=window.sa_event||function(){var a=[].slice.call(arguments);window.sa_event.q?window.sa_event.q.push(a):window.sa_event.q=[a]};</script>
<script>
(function () {
  function track(name, meta) {
    meta = meta || {};
    try { if (window.sa_event) window.sa_event(name, meta); } catch (e) {}
    try {
      var body = JSON.stringify({ event: name, metadata: meta, referrer: document.referrer || "" });
      if (navigator.sendBeacon) navigator.sendBeacon("/event", new Blob([body], { type: "application/json" }));
      else fetch("/event", { method: "POST", headers: { "Content-Type": "application/json" }, body: body, keepalive: true });
    } catch (e) {}
  }
  window.taTrack = track;
  var path = location.pathname.replace(/\/+$/, "") || "/";
  var base = { path: path };
  if (/^\/blog\/.+/.test(path)) track("blog_post_viewed", { path: path, post: path.split("/")[2] });
  else if (path !== "/" && path !== "/towns" && path !== "/blog" && path !== "/about" && path !== "/whats-new" && document.querySelector('form[action="/subscribe"]')) {
    track("town_page_viewed", { path: path, town: path.slice(1) });
  }
  var started = false;
  document.querySelectorAll('form[action="/subscribe"] input').forEach(function (input) {
    input.addEventListener("focus", function () {
      if (started) return; started = true;
      track("signup_started", { path: path, source: input.id.indexOf("ta-exit") === 0 ? "exit_modal" : "main_form" });
    });
  });
  document.querySelectorAll('form[action="/subscribe"]').forEach(function (form) {
    form.addEventListener("submit", function () {
      var place = form.querySelector('input[name="place"]');
      var value = place ? place.value.trim() : "";
      var source = form.id === "ta-exit-form" ? "exit_modal" : "main_form";
      track("signup_submitted", { path: path, source: source, place_type: /^\d{5}$/.test(value) ? "zip" : "town" });
      if (source === "exit_modal") track("exit_modal_converted", { path: path });
    });
  });
  document.querySelectorAll(".sightings a").forEach(function (a) {
    a.addEventListener("click", function () { track("sighting_clicked", { path: path }); });
  });
  var toast = document.getElementById("ta-toast-link");
  if (toast) toast.addEventListener("click", function () { track("popup_clicked", { path: path }); });
  document.addEventListener("click", function (e) {
    var a = e.target.closest ? e.target.closest("a[href]") : null;
    if (!a) return;
    try {
      var url = new URL(a.href);
      if ((url.protocol === "http:" || url.protocol === "https:") && url.host !== location.host) {
        track("outbound_clicked", { path: path, destination: url.host });
      }
    } catch (err) {}
  });
})();
</script>"""

EXIT_MODAL_HTML = """
<style>
.ta-exit { position: fixed; inset: 0; z-index: 60; display: none; align-items: center; justify-content: center; background: rgba(40, 34, 32, 0.45); padding: 16px; }
.ta-exit.show { display: flex; }
.ta-exit-card { background: #fffdf8; border: 1px solid #e8ddd0; border-radius: 20px; box-shadow: 0 18px 50px rgba(40, 34, 32, 0.25); padding: 26px 24px 20px; max-width: 400px; width: 100%; position: relative; font-size: 16px; line-height: 1.5; color: #282220; }
.ta-exit-card h2 { font-family: 'Switzer', Arial, sans-serif; font-size: 24px; margin: 0 0 6px; }
.ta-exit-card p { color: #6b6560; margin: 0 0 16px; }
.ta-exit-card label { display: block; font-weight: 700; font-size: 14px; margin: 0 0 6px; }
.ta-exit-card input { width: 100%; box-sizing: border-box; padding: 12px 14px; border: 1px solid #e8ddd0; border-radius: 12px; font-size: 16px; margin: 0 0 10px; background: #fff; color: #282220; }
.ta-exit-card .notify { width: 100%; padding: 13px; border: 0; border-radius: 999px; background: #282220; color: #fffdf8; font-size: 16px; font-weight: 700; cursor: pointer; }
.ta-exit-card .continue { display: block; text-align: center; margin: 14px 0 0; color: #8a5a2b; font-weight: 700; }
.ta-exit-card .close { position: absolute; top: 8px; right: 10px; width: auto; margin: 0; padding: 4px 9px; background: transparent; border: 0; color: #6b6560; font-size: 18px; line-height: 1; cursor: pointer; }
</style>
<div class="ta-exit" id="ta-exit" role="dialog" aria-modal="true" aria-labelledby="ta-exit-title">
<div class="ta-exit-card">
<button class="close" id="ta-exit-close" aria-label="Close">&times;</button>
<h2 id="ta-exit-title">Before you go&hellip;</h2>
<p>Want an email when a wild turkey is spotted near you? Free, and most weeks are quiet.</p>
<form method="post" action="/subscribe" id="ta-exit-form">
<label for="ta-exit-place">Town or ZIP code</label>
<input type="text" id="ta-exit-place" name="place" placeholder="e.g. Columbia, SC or 29201" required>
<input type="email" id="ta-exit-email" name="email" placeholder="you@example.com" required>
<input type="hidden" name="frequency" value="instant">
<button class="notify" type="submit">Notify me</button>
</form>
<a class="continue" id="ta-exit-continue" href="#" target="_blank" rel="noopener">No thanks, take me there</a>
</div>
</div>
<script>
(function () {
  var KEY = "ta-exit-dismissed", SIGNED = "ta-signed-up";
  function get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } }
  function set(k, v) { try { localStorage.setItem(k, v); } catch (e) {} }
  // Any signup on this device means never ask again.
  document.querySelectorAll('form[action="/subscribe"]').forEach(function (f) {
    f.addEventListener("submit", function () { set(SIGNED, "1"); });
  });
  if (get(SIGNED)) return;
  var dismissed = parseInt(get(KEY) || "0", 10);
  if (dismissed && Date.now() - dismissed < 30 * 86400000) return;
  var modal = document.getElementById("ta-exit");
  var cont = document.getElementById("ta-exit-continue");
  function close() { if (modal.classList.contains("show") && window.taTrack) window.taTrack("exit_modal_dismissed", { path: location.pathname }); modal.classList.remove("show"); set(KEY, String(Date.now())); }
  document.getElementById("ta-exit-close").addEventListener("click", close);
  cont.addEventListener("click", close);
  modal.addEventListener("click", function (e) { if (e.target === modal) close(); });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape") close(); });
  document.addEventListener("click", function (e) {
    if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    var a = e.target.closest ? e.target.closest("a[href]") : null;
    if (!a || a.id === "ta-exit-continue") return;
    var url;
    try { url = new URL(a.href); } catch (err) { return; }
    if ((url.protocol !== "http:" && url.protocol !== "https:") || url.host === location.host) return;
    e.preventDefault();
    cont.href = a.href;
    var place = document.getElementById("place");
    if (place && place.value) document.getElementById("ta-exit-place").value = place.value;
    modal.classList.add("show");
    if (window.taTrack) window.taTrack("exit_modal_shown", { path: location.pathname });
  });
})();
</script>
"""


def page(message="", selected=DEFAULT_TOWN, email="", title=None,
         description=None, og_description=None, canonical_url=None,
         extra_faq=None, extra_section="", show_faq_heading=True,
         heading=None, include_generic_faq=True, og_image=None, place=None,
         popup_html="", analytics_event=None):
    import html
    email = html.escape(email, quote=True)
    # New hero (Dec 10, 2026): town pages derive their hero town from
    # their heading ("Turkey Alert in Columbia, SC"); the homepage and
    # error pages show the generic "near you" hero. `place` pre-fills
    # the town/ZIP box; on town pages it defaults to that town.
    hero_town = ""
    if heading and heading.startswith("Turkey Alert in "):
        hero_town = heading[len("Turkey Alert in "):]
    if place is None:
        place = hero_town
    place_value = html.escape(place, quote=True)
    if hero_town:
        hero_place = hero_town.rsplit(", ", 1)[0]
        hero_scope = hero_town
    else:
        hero_place = "you"
        hero_scope = "you"
    if title is None:
        title = "Turkey Alert | Get Notified When a Wild Turkey Is Spotted Near You"
    if description is None:
        description = "Get an email when a Wild Turkey is reported near your town. Free wild turkey sighting alerts for any town in the US."
    if og_description is None:
        og_description = "Get an email when a Wild Turkey is reported near your town. Free alerts for any town in the US."
    if canonical_url is None:
        canonical_url = "https://turkeyalert.com/"
    if heading is None:
        heading = "Turkey Alert"
    extra_faq = extra_faq or []
    # Town FAQs can carry sources: (question, answer, [(label, url), ...]).
    # Footnote markers like [1] in the answer become superscripts, and the
    # sources render as a small numbered list under the answer. Items
    # without sources render exactly as before.
    extra_faq_html = "".join(_render_faq_item(item) for item in extra_faq)
    if extra_faq:
        extra_json = json.dumps({
            "@context": "https://schema.org",
            "@type": "FAQPage",
            "mainEntity": [
                {"@type": "Question", "name": item[0],
                 "acceptedAnswer": {"@type": "Answer",
                                    "text": re.sub(r"\[\d+\]", "", item[1])}}
                for item in extra_faq
            ],
        })
        extra_faq_jsonld = f'<script type="application/ld+json">\n{extra_json}\n</script>'
    else:
        extra_faq_jsonld = ""
    # Town pages only (not the homepage, per Dan Dec 16, 2026): a small
    # learn-more link set to the top guides, descriptive anchors.
    learn_html = ""
    if hero_town:
        learn_html = (
            '<div class="faq"><h2>Learn about your turkeys</h2>'
            '<p>New to the flock? Start with '
            '<a href="/blog/can-wild-turkeys-fly">can wild turkeys fly</a>, '
            '<a href="/blog/how-to-get-turkeys-to-your-backyard">how to attract '
            'wild turkeys to your property</a>, '
            '<a href="/blog/where-do-wild-turkeys-sleep">where wild turkeys '
            'sleep at night</a>, and '
            '<a href="/blog/why-do-wild-turkeys-gobble">why wild turkeys '
            'gobble</a>.</p></div>\n'
        )
    faq_heading_html = "<h2>Questions</h2>\n" if show_faq_heading else ""
    generic_faq_html = GENERIC_FAQ_HTML if include_generic_faq else ""
    faq_jsonld = FAQ_JSONLD if include_generic_faq else ""
    # Preview image for link shares. Only pages passed an og_image get
    # one, so the card shows the photo; the page itself looks the same.
    if og_image:
        twitter_card = "summary_large_image"
        og_image_html = (
            f'<meta property="og:image" content="{og_image}">\n'
            '<meta property="og:image:width" content="1280">\n'
            '<meta property="og:image:height" content="853">\n'
            f'<meta name="twitter:image" content="{og_image}">\n'
        )
    else:
        twitter_card = "summary"
        og_image_html = ""
    if analytics_event:
        import json as _json
        analytics_html = "<script>window.addEventListener('load',function(){if(window.taTrack)window.taTrack(" + _json.dumps(analytics_event[0]) + "," + _json.dumps(analytics_event[1]) + ");});</script>"
    else:
        analytics_html = ""
    return f"""<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<meta name="description" content="{description}">
<meta name="robots" content="index, follow">
<link rel="canonical" href="{canonical_url}">
<meta name="theme-color" content="#8a5a2b">
<!-- 100% privacy-first analytics -->
<script async src="https://scripts.simpleanalyticscdn.com/latest.js"></script>
{ANALYTICS_JS}
<meta property="og:type" content="website">
<meta property="og:site_name" content="Turkey Alert">
<meta property="og:title" content="{title}">
<meta property="og:description" content="{og_description}">
<meta property="og:url" content="{canonical_url}">
{og_image_html}<meta name="twitter:card" content="{twitter_card}">
<meta name="twitter:title" content="{title}">
<meta name="twitter:description" content="{og_description}">
{faq_jsonld}
{extra_faq_jsonld}
<script type="application/ld+json">
{{
  "@context": "https://schema.org",
  "@type": "WebApplication",
  "name": "Turkey Alert",
  "applicationCategory": "UtilitiesApplication",
  "operatingSystem": "Any",
  "isAccessibleForFree": true,
  "url": "{canonical_url}",
  "description": "{description}",
  "author": {{"@type": "Person", "name": "Dan Staub", "url": "https://www.danstaub.com"}}
}}
</script>
<link rel="icon" href="data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 100 100%22><text y=%22.9em%22 font-size=%2290%22>🦃</text></svg>">
<link rel="icon" type="image/png" sizes="64x64" href="/favicon.png">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<link href="https://api.fontshare.com/v2/css?f[]=switzer@400,700&display=swap" rel="stylesheet">
<link href="https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;600;700&display=swap" rel="stylesheet">
<style>
/* Type: same as danstaub.com, body DM Sans 18px / 28px, headings Switzer.
   Colors: different, warm light palette from the Turkey Alert mockup,
   not danstaub.com Yale Blue / cream. */
body {{ font-family: 'DM Sans', system-ui, sans-serif; font-size: 18px; line-height: 28px; color: #282220; background: #faf6ef; margin: 0; padding: 48px 16px; }}
.card {{ max-width: 560px; margin: 0 auto; background: #fffdf8; border: 1px solid #e8ddd0; border-radius: 20px; padding: 32px 28px; box-shadow: 0 8px 30px rgba(40, 34, 32, 0.08); }}
h1 {{ font-family: 'Switzer', Arial, sans-serif; font-size: 34px; line-height: 1.1; letter-spacing: -0.5px; margin: 12px 0 8px; }}
h1 .turkey {{ font-size: 44px; display: block; margin-bottom: 4px; }}
p {{ margin: 0 0 8px; }}
input, select, button {{ font-family: 'DM Sans', system-ui, sans-serif; font-size: 16px; padding: 12px 14px; margin: 6px 0 18px; }}
input, select {{ width: 100%; box-sizing: border-box; border: 1px solid #e8ddd0; border-radius: 12px; background: #fff; color: #282220; }}
button {{ width: 100%; box-sizing: border-box; font-size: 17px; font-weight: 700; padding: 14px; border: 0; border-radius: 999px; background: #8a5a2b; color: #fff; cursor: pointer; }}
button:hover {{ background: #74491f; }}
label {{ font-size: 13px; font-weight: 700; letter-spacing: 0.06em; text-transform: uppercase; display: block; margin-top: 1rem; }}
.note {{ color: #6b6560; font-size: 14px; line-height: 1.5; }}
.attribution {{ color: #6b6560; font-size: 12px; line-height: 1.6; text-align: center; margin: 20px 0 0; white-space: nowrap; }}
.hero {{ max-width: 920px; margin: 0 auto 8px; text-align: center; padding: 0 8px; }}
.eyebrow {{ font-size: 15px; font-weight: 700; letter-spacing: .08em; text-transform: uppercase; color: #8a5a2b; }}
.eyebrow .turkey {{ font-size: 28px; vertical-align: -5px; margin-right: 6px; }}
.hero h1 {{ font-size: 52px; line-height: 1.05; letter-spacing: -1.5px; margin: 16px 0 4px; }}
.hero h1 .hl {{ background: #f7ddd3; padding: 0 12px; border-radius: 8px; white-space: nowrap; }}
.scribble {{ display: block; margin: 0 auto; width: 170px; height: 18px; }}
.hero .sub {{ max-width: 580px; margin: 14px auto 0; color: #6b6560; }}
.pillrow {{ display: flex; gap: 8px; background: #fff; border: 1px solid #e8ddd0; border-radius: 999px; padding: 6px 6px 6px 18px; margin: 14px 0 6px; }}
.pillrow input {{ flex: 1; min-width: 0; width: auto; border: 0; outline: none; padding: 10px 0; margin: 0; background: transparent; }}
.pillrow button {{ flex-shrink: 0; width: auto; padding: 12px 18px; margin: 0; white-space: nowrap; }}
.attribution a {{ color: #8a5a2b; }}
.madeby {{ color: #6b6560; font-size: 13px; line-height: 1.6; text-align: center; margin: 12px 0 0; }}
.madeby a {{ color: #8a5a2b; }}
.faq {{ margin-top: 32px; border-top: 1px solid #e8ddd0; padding-top: 8px; }}
.faq h2 {{ font-family: 'Switzer', Arial, sans-serif; font-size: 22px; margin: 16px 0 4px; }}
.faq details {{ border-bottom: 1px solid #e8ddd0; padding: 12px 0; }}
.faq summary {{ display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; cursor: pointer; font-weight: 700; font-size: 16px; list-style: none; }}
.faq summary::-webkit-details-marker {{ display: none; }}
.faq summary::after {{ content: "+"; flex-shrink: 0; color: #8a5a2b; }}
.faq details[open] summary::after {{ content: "\\2212"; color: #8a5a2b; }}
.faq details p {{ color: #6b6560; font-size: 15px; line-height: 1.5; margin: 8px 0 4px; }}
.faq sup {{ font-size: 11px; color: #8a5a2b; }}
.faq .sources {{ margin: 10px 0 4px; }}
.faq .sources p {{ font-size: 13px; font-weight: 700; margin: 0 0 2px; color: #282220; }}
.faq .sources ol {{ margin: 0; padding-left: 18px; }}
.faq .sources li {{ font-size: 13px; line-height: 1.5; color: #6b6560; margin: 2px 0; }}
.faq .sources a {{ color: #8a5a2b; }}
.sightings {{ margin-top: 28px; }}
.sightings a {{ color: #8a5a2b; }}
.sightings h2 {{ font-family: 'Switzer', Arial, sans-serif; font-size: 22px; margin: 16px 0 4px; }}
.sightings h3 {{ font-family: 'Switzer', Arial, sans-serif; font-size: 16px; margin: 14px 0 2px; }}
.sightings ul {{ margin: 8px 0; padding-left: 0; list-style: none; }}
.sightings li {{ display: flex; align-items: center; gap: 10px; margin: 8px 0; font-size: 15px; line-height: 1.4; }}
.sightings li a {{ color: #282220; text-decoration: none; }}
.sightings li a strong {{ color: #8a5a2b; }}
.sightings .state-icon {{ width: 26px; height: 26px; flex-shrink: 0; fill: #8a5a2b; }}
.ta-toast {{ position: fixed; left: 16px; bottom: 16px; z-index: 50; max-width: 330px; background: #fffdf8; border: 1px solid #e8ddd0; border-radius: 16px; box-shadow: 0 10px 34px rgba(40, 34, 32, 0.18); padding: 14px 38px 14px 16px; font-size: 15px; line-height: 1.45; opacity: 0; transform: translateY(12px); pointer-events: none; transition: opacity .35s ease, transform .35s ease; }}
.ta-toast.show {{ opacity: 1; transform: translateY(0); pointer-events: auto; }}
.ta-toast a {{ color: #282220; text-decoration: none; }}
.ta-toast strong {{ color: #8a5a2b; }}
.ta-toast .when {{ color: #6b6560; }}
.ta-toast .close {{ position: absolute; top: 6px; right: 6px; width: auto; margin: 0; padding: 4px 9px; background: transparent; color: #6b6560; font-size: 16px; line-height: 1; }}
.ta-toast .close:hover {{ background: transparent; color: #282220; }}
@media (max-width: 700px) {{ .ta-toast {{ left: 12px; right: 12px; bottom: 12px; max-width: none; }} }}
@media (max-width: 700px) {{ .hero h1 {{ font-size: 40px; }} .pillrow {{ padding: 4px 4px 4px 14px; gap: 6px; }} .pillrow input {{ font-size: 14px; }} .pillrow button {{ padding: 10px 14px; font-size: 14px; }} }}
</style></head>
<body>
<div class="hero">
<div class="eyebrow"><span class="turkey">🦃</span>Turkey Alert</div>
<h1>Never miss a <span class="hl">wild turkey</span><br>near {hero_place}.</h1>
<svg class="scribble" viewBox="0 0 170 18" aria-hidden="true"><path d="M4 12 C 40 4, 70 16, 100 9 S 150 6, 166 10" fill="none" stroke="#8a5a2b" stroke-width="3" stroke-linecap="round"/><path d="M6 16 C 44 9, 74 18, 104 12 S 150 10, 164 14" fill="none" stroke="#8a5a2b" stroke-width="2" stroke-linecap="round" opacity=".55"/></svg>
<p class="sub">An email when a wild turkey is spotted near {hero_scope}. Most weeks are quiet, then one struts into town.</p>
</div>
<div class="card">
{message}
<form method="post" action="/subscribe">
<label for="place">Town or ZIP code</label>
<input type="text" id="place" name="place" placeholder="e.g. Columbia, SC or 29201" value="{place_value}" required>
<input type="hidden" name="frequency" value="instant">
<div class="pillrow">
<input type="email" id="email" name="email" placeholder="you@example.com" value="{email}" required>
<button type="submit">Notify me</button>
</div>
</form>
{extra_section}{learn_html}<div class="faq">
{faq_heading_html}{extra_faq_html}{generic_faq_html}</div>
<p class="madeby"><a href="/">Home</a> &middot; <a href="/towns">Towns</a> &middot; <a href="/blog">Blog</a> &middot; <a href="/whats-new">What&rsquo;s new</a> &middot; <a href="/about">About</a></p>
</div>
{popup_html}{EXIT_MODAL_HTML}{analytics_html}</body></html>
"""


CAMBRIDGE_FAQ = [
    ("Where are wild turkeys seen in Cambridge, MA?",
     "Around Harvard Square and Harvard Yard[1], along Massachusetts Avenue[1], and on residential side streets between Harvard and Central Square. Sightings cluster where there is open grass and foot traffic.",
     [("Harvard Magazine: Summer in the City",
       "https://www.harvardmagazine.com/2019/08/summer-in-the-city")]),
    ("Why are there so many wild turkeys in Cambridge?",
     "Turkeys were reintroduced across Massachusetts starting in the 1970s[1] and adapted well to city life. The state now has an estimated 30,000 to 35,000 wild turkeys[1].",
     [("MassWildlife: MassWildlife Monthly, November 2024",
       "https://www.mass.gov/info-details/masswildlife-monthly-november-2024")]),
]

# Shared "why so many" answers, grounded in reporting.
WHY_NATIONAL = ("Wild turkeys were nearly wiped out across the US by the early "
    "1900s[1][2], then brought back by restoration programs[1]. They adapted well to "
    "suburbs and cities, and today they are found in every state but Alaska[3].")
WHY_NATIONAL_SOURCES = [
    ("National Wild Turkey Federation: State by State, America's Wild Turkey Comeback",
     "https://www.nwtf.org/content-hub/state-by-state-americas-wild-turkey-comeback"),
    ("Colorado Outdoors (CPW): Conservation Programs Help Colorado's Fish and Wildlife Thrive",
     "https://coloradooutdoorsmag.com/2017/08/22/thanks-to-conservation-programs-colorados-fish-and-wildlife-are-thriving-2/amp/"),
    ("MassWildlife: MassWildlife Monthly, November 2024",
     "https://www.mass.gov/info-details/masswildlife-monthly-november-2024"),
]
WHY_ILLINOIS = ("Wild turkeys were wiped out in Illinois by 1910[1], then "
    "reintroduced starting in the late 1950s[1]. The population boomed to about "
    "150,000 statewide[1], and they are now found in every county in Illinois[1].")
WHY_ILLINOIS_SOURCES = [
    ("Lake County Forest Preserves: The Real Thanksgiving Turkey",
     "https://lakecountynature.com/2014/11/20/the-real-thanksgiving-turkey/"),
]
WHY_NEW_JERSEY = ("Wild turkeys were nearly wiped out in New Jersey[1], then "
    "restored[1]. They are now found in all 21 counties, and have adapted well "
    "to suburban neighborhoods[2].")
WHY_NEW_JERSEY_SOURCES = [
    ("New Jersey Division of Fish and Wildlife: Wild Turkey",
     "https://dep.nj.gov/njfw/wildlife/wild-turkey/"),
    ("New Jersey Conservation Foundation: Turkey Time",
     "https://www.njconservation.org/turkey-time/"),
]

STATEN_ISLAND_FAQ = [
    ("Where are wild turkeys seen in Staten Island, NY?",
     "Around Staten Island University Hospital, Stapleton, Ocean Breeze, and Dongan Hills.[1] Sightings cluster where there is open grass and foot traffic.",
     [("New York Post: Inside Staten Island's Wild Turkey Invasion",
       "https://nypost.com/2026/11/18/lifestyle/inside-staten-islands-wild-turkey-invasion/")]),
    ("Why are there so many wild turkeys in Staten Island?",
     WHY_NATIONAL,
     WHY_NATIONAL_SOURCES),
]

ROCHESTER_FAQ = [
    ("Where are wild turkeys seen in Rochester, NY?",
     "Around Genesee Valley Park, where Genny the turkey roams[1], and on residential streets nearby. Sightings cluster where there is open grass and foot traffic.",
     [("WHEC News10NBC: He's Part of the Neighborhood, Turkey Becomes Mascot in Rochester's 19th Ward",
       "https://www.wysl1040.com/hes-part-of-the-neighborhood-turkey-becomes-mascot-in-rochesters-19th-ward/")]),
    ("Why are there so many wild turkeys in Rochester?",
     WHY_NATIONAL,
     WHY_NATIONAL_SOURCES),
]

WINTHROP_HARBOR_FAQ = [
    ("Where are wild turkeys seen in Winthrop Harbor, IL?",
     "Through neighborhood yards, roosting in nearby oak trees. The seven birds locals call the Magnificent Seven strut through the village.[1] Sightings cluster where there is open grass and foot traffic.",
     [("Chicago Tribune / Courier-News: A Holiday Success Story",
       "https://edition.pagesuite.com/tribune/article_popover.aspx?guid=e167f91f-4f49-4b8c-bece-33825ebab35e")]),
    ("Why are there so many wild turkeys in Winthrop Harbor?",
     WHY_ILLINOIS,
     WHY_ILLINOIS_SOURCES),
]

EVANSTON_FAQ = [
    ("Where are wild turkeys seen in Evanston, IL?",
     "Around residential neighborhoods, yards, and open grass. Sightings cluster where there is open grass and foot traffic."),
    ("Why are there so many wild turkeys in Evanston?",
     WHY_ILLINOIS,
     WHY_ILLINOIS_SOURCES),
]

BEVERLY_FAQ = [
    ("Where are wild turkeys seen in Beverly, Chicago, IL?",
     "Around front yards and residential streets in Beverly. Sightings cluster where there is open grass and foot traffic."),
    ("Why are there so many wild turkeys in Beverly?",
     WHY_ILLINOIS,
     WHY_ILLINOIS_SOURCES),
]

SOUTH_HOLLAND_FAQ = [
    ("Where are wild turkeys seen in South Holland, IL?",
     "Around Sand Ridge Nature Center and its woodland clearings.[1] Sightings cluster where there is open grass and foot traffic.",
     [("Chicago Tribune / Courier-News: A Holiday Success Story",
       "https://edition.pagesuite.com/tribune/article_popover.aspx?guid=e167f91f-4f49-4b8c-bece-33825ebab35e")]),
    ("Why are there so many wild turkeys in South Holland?",
     WHY_ILLINOIS,
     WHY_ILLINOIS_SOURCES),
]

BULL_VALLEY_FAQ = [
    ("Where are wild turkeys seen in Bull Valley, IL?",
     "On village roads, in yards and fields, and around the oak woods. The birds here rule the road and move at their own pace.[1] Sightings cluster where there is open grass and foot traffic.",
     [("Chicago Tribune / Courier-News: A Holiday Success Story",
       "https://edition.pagesuite.com/tribune/article_popover.aspx?guid=e167f91f-4f49-4b8c-bece-33825ebab35e")]),
    ("Why are there so many wild turkeys in Bull Valley?",
     WHY_ILLINOIS,
     WHY_ILLINOIS_SOURCES),
]

PITTSBURGH_FAQ = [
    ("Where are wild turkeys seen in Pittsburgh, PA?",
     "Around Brighton Heights, especially Woods Run Avenue, where a flock has chased pedestrians.[1] Sightings cluster where there is open grass and foot traffic.",
     [("RMU Sentry Media: Turkey Turmoil Unfolds in Pittsburgh Neighborhood",
       "https://www.rmusentrymedia.com/news/turkey-turmoil-unfolds-in-pittsburgh-neighborhood/")]),
    ("Why are there so many wild turkeys in Pittsburgh?",
     WHY_NATIONAL,
     WHY_NATIONAL_SOURCES),
]

MINNEAPOLIS_FAQ = [
    ("Where are wild turkeys seen in Minneapolis, MN?",
     "Around residential neighborhoods like Standish, in backyards and on quiet streets. Sightings cluster where there is open grass and foot traffic."),
    ("Why are there so many wild turkeys in Minneapolis?",
     WHY_NATIONAL,
     WHY_NATIONAL_SOURCES),
]

TOMS_RIVER_FAQ = [
    ("Where are wild turkeys seen in Toms River, NJ?",
     "In the Holiday City section, on lawns, streets, and even roofs. A flock of 40 to 60 turkeys roams there.[1] Sightings cluster where there is open grass and foot traffic.",
     [("Asbury Park Press: N.J. to Remove Aggressive Wild Turkeys From Toms River's Holiday City",
       "https://7d53629b-cbbf-40a1-9516-a3f91b08fe10.p.creative-connect-beta.gannettdigital.com/story/news/local/animals/2019/11/13/nj-remove-aggressive-wild-turkeys-toms-rivers-holiday-city/2582738001/")]),
    ("Why are there so many wild turkeys in Toms River?",
     WHY_NEW_JERSEY,
     WHY_NEW_JERSEY_SOURCES),
]

AVA_FAQ = [
    ("Where are wild turkeys seen in Ava, MO?",
     "Around Ava and the Mark Twain National Forest, in oak woods, clearings, and along quiet forest roads. Sightings cluster at forest edges, in clearings, and along quiet roads."),
    ("Why are there so many wild turkeys in Ava?",
     WHY_NATIONAL,
     WHY_NATIONAL_SOURCES),
]

SPRINGFIELD_FAQ = [
    ("Where are wild turkeys seen in Springfield, MO?",
     "Around the Springfield Conservation Nature Center and Wilson's Creek National Battlefield, in oak-hickory woods, glades, and along trails, plus yards and clearings around Lake Springfield. Sightings cluster at forest edges, in clearings, and along quiet roads."),
    ("Why are there so many wild turkeys in Springfield?",
     WHY_NATIONAL,
     WHY_NATIONAL_SOURCES),
]

CUSTER_FAQ = [
    ("Where are wild turkeys seen in Custer, SD?",
     "Around Custer and the Black Hills, in pine forest and meadows, and along roads near Custer State Park.[1] Sightings cluster at forest edges, in clearings, and along quiet roads.",
     [("BlackHills.org: Wild Turkeys",
       "https://BlackHills.org/wildlife/wild-turkeys.html")]),
    ("Why are there so many wild turkeys in Custer?",
     WHY_NATIONAL,
     WHY_NATIONAL_SOURCES),
]

KERRVILLE_FAQ = [
    ("Where are wild turkeys seen in Kerrville, TX?",
     "Around Kerrville and the Texas Hill Country, in oak-juniper woodlands and along the Guadalupe River. Sightings cluster at woodland edges, in clearings, and along quiet roads."),
    ("Why are there so many wild turkeys in Kerrville?",
     WHY_NATIONAL,
     WHY_NATIONAL_SOURCES),
]

OCALA_FAQ = [
    ("Where are wild turkeys seen in Ocala, FL?",
     "Around Ocala and the Ocala National Forest, in pine flatwoods and oak hammocks. Sightings cluster at forest edges, in clearings, and along quiet roads."),
    ("Why are there so many wild turkeys in Ocala?",
     WHY_NATIONAL,
     WHY_NATIONAL_SOURCES),
]

KANE_FAQ = [
    ("Where are wild turkeys seen in Kane, PA?",
     "Around Kane and the Allegheny National Forest, in hardwood forest and along forest roads. Sightings cluster at forest edges, in clearings, and along quiet roads."),
    ("Why are there so many wild turkeys in Kane?",
     WHY_NATIONAL,
     WHY_NATIONAL_SOURCES),
]

EMPORIA_FAQ = [
    ("Where are wild turkeys seen in Emporia, KS?",
     "Around Emporia and the Flint Hills, in tallgrass prairie and oak woodlands along creeks. Sightings cluster at woodland edges, in clearings, and along quiet roads."),
    ("Why are there so many wild turkeys in Emporia?",
     WHY_NATIONAL,
     WHY_NATIONAL_SOURCES),
]

TALLADEGA_FAQ = [
    ("Where are wild turkeys seen in Talladega, AL?",
     "Around Talladega and the Talladega National Forest, in oak-pine woods and along forest roads. Sightings cluster at forest edges, in clearings, and along quiet roads."),
    ("Why are there so many wild turkeys in Talladega?",
     WHY_NATIONAL,
     WHY_NATIONAL_SOURCES),
]

BLACK_RIVER_FALLS_FAQ = [
    ("Where are wild turkeys seen in Black River Falls, WI?",
     "Around Black River Falls and the Black River State Forest[1], in oak-pine woods and along forest roads. Sightings cluster at forest edges, in clearings, and along quiet roads.",
     [("Wisconsin DNR: Black River State Forest",
       "https://dnr.wisconsin.gov/topic/StateForests/blackriver/recreation/hunting")]),
    ("Why are there so many wild turkeys in Black River Falls?",
     WHY_NATIONAL,
     WHY_NATIONAL_SOURCES),
]

CHARLOTTE_FAQ = [
    ("Where are wild turkeys seen in Charlotte, NC?",
     "Around the north side, near Huntersville and Lake Norman: Killian Farm Road, the Torrence Creek Greenway, and Cowan's Ford Wildlife Refuge[1]. Wild turkeys are rare in Mecklenburg County[1], so a sighting here is a good one. Sightings cluster where there is open grass and foot traffic.",
     [("Carolina Bird Club: Wild Turkey",
       "https://www.carolinabirdclub.org/BOCC/Non-Passerines/03%20Turkeys/Wild%20Turkey.pdf")]),
    ("Why are there wild turkeys in Charlotte, NC?",
     "Wild turkeys were nearly wiped out in North Carolina by the early 1900s[1], down to about 2,000 birds statewide by 1970[1]. The NC Wildlife Resources Commission then spent 50 years trapping and moving wild turkeys to new ground, 6,031 birds to 358 sites[1], and the population is now about 270,000 across all 100 counties[1].",
     [("NC Wildlife Resources Commission: Wild Turkey",
       "https://www.ncwildlife.gov/species/wild-turkey")]),
]

LOUISVILLE_WHY = (
    "Wild turkeys nearly disappeared from Kentucky, down to an estimated "
    "850 birds statewide in 1954[1]. Restoration released over 6,700 birds "
    "from 1978 to 1997[1], and flocks are now present in all 120 counties[1]. "
    "Around Louisville they have the Ohio River corridor and Jefferson "
    "Memorial Forest, the largest municipally run forest in the country[2], "
    "with more than 6,000 acres[3] on the city's south side. That is why the "
    "most consistent sightings are just across the river at Rose Hill in "
    "Jeffersonville and near Charlestown State Park in Indiana."
)

LOUISVILLE_FAQ = [
    ("Where are wild turkeys seen in Louisville, KY?",
     "Around Rose Hill in Jeffersonville, just across the Ohio River, where groups of 6 have been reported on eBird again and again, and near Charlestown State Park in Indiana. Sightings cluster where there is open grass and foot traffic."),
    ("Why are there wild turkeys in Louisville, KY?",
     LOUISVILLE_WHY,
     [("Kentucky Department of Fish and Wildlife Resources: 2017 Wild Turkey Status Report",
       "https://fw.ky.gov/Hunt/Documents/WildTurkeyStatusReport2017.pdf"),
      ("Trust for Public Land: 400 Acres Added to Jefferson Memorial Forest",
       "https://www.tpl.org/media-room/400-acres-added-jefferson-memorial-forest-ky"),
      ("Kentucky Energy and Environment Cabinet: Jefferson Memorial Forest",
       "https://eec.ky.gov/Nature-Preserves/Locations/Pages/Jefferson-Memorial-Forest.aspx")]),
]

FORT_COLLINS_WHY = (
    "Colorado had no open season on wild turkeys from 1899 until a "
    "three-day season in October 1949[1]. The state began building the "
    "population back up in the late 1930s and early 1940s, and extensive "
    "trapping and transplanting from 1943 raised it from 6,000 to 18,000 "
    "birds[1]. Colorado Parks and Wildlife later launched an aggressive "
    "reintroduction with the National Wild Turkey Federation in the "
    "1980s[2], and the statewide population is now more than 35,000 birds "
    "in 53 of 64 counties[2]. Fort Collins sits where the two meet: native "
    "Merriam's turkeys live in the foothills and mountain meadows west of "
    "I-25 around Horsetooth Reservoir and Lory State Park[2][4], and Rio "
    "Grande turkeys were introduced to riparian corridors on the Eastern "
    "Plains[3]. That is why the most consistent sightings are just east of "
    "town around Loveland and Wellington, and along the trails where the "
    "well-known local turkey, Arrow, has roamed for years."
)

FORT_COLLINS_FAQ = [
    ("Where are wild turkeys seen in Fort Collins, CO?",
     "On the east side around Loveland and Wellington: a flock of about 50 was reported on West County Road 18E in Loveland, 21 near the I-25 frontage road in Wellington, and smaller groups along US Highway 34. Turkeys also roam the trails around Fort Collins itself, where the well-known local turkey Arrow has been seen for years. Sightings cluster where there is open grass and foot traffic."),
    ("Why are there wild turkeys in Fort Collins, CO?",
     FORT_COLLINS_WHY,
     [("US Fish and Wildlife Service: Federal Aid Helps Wild Turkey Restoration (Feb. 27, 1950)",
       "https://www.fws.gov/sites/default/files/documents/historic-news-releases/1950/19500227.PDF"),
      ("Colorado Outdoors (CPW): Conservation Programs Help Colorado's Fish and Wildlife Thrive",
       "https://coloradooutdoorsmag.com/2017/08/22/thanks-to-conservation-programs-colorados-fish-and-wildlife-are-thriving-2/amp/"),
      ("Colorado Parks and Wildlife: Turkey Conservation and Management",
       "https://cpw.state.co.us/activities/hunting/turkey-hunting/turkey-conservation-and-management"),
      ("Colorado Parks and Wildlife: Wild Turkey",
       "https://cpw.state.co.us/species/turkey")]),
]

# Madison, WI: the sample page for the academic citation style. Footnote
# markers like [1] in an answer render as superscripts, and each answer
# carries a small numbered Sources list. Only authoritative sources:
# state agency and university pages. No single eBird checklists.
MADISON_WHY = (
    "Wild turkeys were gone from Wisconsin by the early 1900s, the last "
    "one recorded in Lafayette County in 1881.[1][2] In January 1976 the "
    "Wisconsin DNR brought 29 wild turkeys from Missouri and released "
    "them in Vernon County, and 334 more followed over the next nine "
    "years.[2] The birds spread to all 72 counties.[2] In Madison they "
    "settled into the UW Arboretum and the city's leafy neighborhoods, "
    "where mature trees give them roosting spots and lawns give them "
    "food.[3]"
)

MADISON_FAQ = [
    ("Where are wild turkeys seen in Madison, WI?",
     "Year-round in the UW Arboretum and the Eagle Heights area, and "
     "wandering lawns around campus and through neighborhoods all over "
     "Madison.[1] Sightings cluster where there is open grass and foot "
     "traffic.",
     [("Wisconsin Alumni Association: Turkeys on Campus",
       "https://www.uwalumni.com/news/turkeys-on-campus/")]),
    ("Why are there wild turkeys in Madison, WI?",
     MADISON_WHY,
     [("UW-Madison Division of Extension: Giving Thanks for Turkeys in Wisconsin",
       "https://naturalresources.extension.wisc.edu/giving-thanks-for-turkeys-in-wisconsin/"),
      ("Wisconsin DNR: Things You (Probably) Didn't Know About Wisconsin's Wild Turkeys",
       "https://dnr.wisconsin.gov/topic/research/snapshot/articles/Nov2026"),
      ("Wisconsin Alumni Association: Turkeys on Campus",
       "https://www.uwalumni.com/news/turkeys-on-campus/")]),
]

# Columbia, SC: same academic citation style as Madison. Only
# authoritative sources: state agency and National Park Service pages.
# No single eBird checklists.
COLUMBIA_WHY = (
    "Wild turkeys once thrived across South Carolina, but in the "
    "piedmont and coastal plain they declined dramatically in the early "
    "1900s as habitat was lost and birds were taken faster than they "
    "could recover[1]. The state brought them back by live-trapping wild "
    "birds and moving them: 328 turkeys were trapped in the Francis "
    "Marion National Forest and relocated from 1951 to 1958[1], and a "
    "coastal plain restoration plan begun in 1975 eventually restocked "
    "3,716 turkeys on 205 sites statewide[1]. Wild turkeys are now "
    "present in all 46 South Carolina counties[1]. Around Columbia, the "
    "Congaree River bottomland hardwood forest southeast of the city is "
    "the habitat they use, and Park Service bird monitoring found them "
    "at about half of its survey sites there[2]."
)

COLUMBIA_FAQ = [
    ("Where are wild turkeys seen in Columbia, SC?",
     "Congaree National Park, about 18 miles southeast of Columbia[1]. "
     "The park protects an old-growth bottomland hardwood forest, and "
     "National Park Service bird monitoring detected wild turkeys at 52% "
     "of its survey sites there[1].",
     [("National Park Service: Congaree National Park Landbird Community Monitoring, 2017",
       "https://irma.nps.gov/DataStore/DownloadFile/671426")]),
    ("Why are there wild turkeys in Columbia, SC?",
     COLUMBIA_WHY,
     [("South Carolina DNR: DNR on the Forefront of Successful Wild Turkey Re-Introduction Efforts",
       "https://www.dnr.sc.gov/news/yr2014/nov27/nov27_restore.html"),
      ("National Park Service: Congaree National Park Landbird Community Monitoring, 2017",
       "https://irma.nps.gov/DataStore/DownloadFile/671426")]),
]

ROSWELL_WHY = (
    "Wild turkeys were nearly gone from Georgia by the early 1900s, "
    "after decades of being taken faster than they could recover and "
    "losing forest habitat[1]. In 1973 the state counted about 17,000 "
    "birds, and Georgia's wildlife agency started a restoration program "
    "that trapped and moved more than 4,800 wild turkeys to over 300 "
    "sites across the state[1]. The program ended in 1996, and the "
    "population has since grown to over 400,000 birds[1], so turkeys are "
    "now common even in metro Atlanta, including the river woods around "
    "Roswell."
)

ROSWELL_FAQ = [
    ("Where are wild turkeys seen in Roswell, GA?",
     "Along the Chattahoochee River corridor, around Vickery Creek and "
     "the Chattahoochee Nature Center. The undisturbed riverbank forests "
     "of the Chattahoochee River National Recreation Area are home to "
     "large populations of wild turkeys[1].",
     [("SherpaGuides: Chattahoochee River National Recreation Area",
       "https://SherpaGuides.com/georgia/wildlife_viewing/atlanta_metro/29.html")]),
    ("Why are there wild turkeys in Roswell, GA?",
     ROSWELL_WHY,
     [("Georgia Department of Natural Resources: Eastern Wild Turkey Fact Sheet",
       "https://dlg.usg.edu/record/dlg_ggpd_s-ga-bn200-pg2-bm1-b2005-bw54-belec-p-btext/fulltext.text")]),
]

_SIGHTINGS_CACHE = {}
_SIGHTINGS_TTL = 1800  # 30 minutes, matches the poll interval


def fetch_recent_sightings(lat, lng):
    """Recent Wild Turkey observations near a town, from eBird and iNaturalist. Returns a
    list of observations or []. Never raises: no key, a failed fetch, or
    no sightings all mean the section is simply left off the page."""
    api_key = os.environ.get("EBIRD_API_KEY", "")
    url = (
        "https://api.ebird.org/v2/data/obs/geo/recent/wiltur"
        f"?lat={lat}&lng={lng}&dist=40&back=7"
        "&maxResults=10&includeProvisional=false"
    )
    req = urllib.request.Request(url, headers={"x-ebirdapitoken": api_key or "", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            obs_list = json.load(resp) if api_key else []
    except Exception as e:
        print(f"eBird sightings fetch failed for {lat},{lng}: {e}", file=sys.stderr)
        obs_list = []
    for o in obs_list:
        o["source"] = "ebird"
    try:
        import turkey_alert
        obs_list += turkey_alert.fetch_inaturalist(lat, lng, 40)
    except Exception as e:
        print(f"iNaturalist sightings fetch failed for {lat},{lng}: {e}", file=sys.stderr)
    obs_list.sort(key=lambda o: o.get("obsDt", ""), reverse=True)
    return obs_list[:10]


def _cached_sightings(town, lat, lng):
    """Recent sightings for one town, cached 30 minutes per town."""
    now = time.time()
    cached = _SIGHTINGS_CACHE.get(town)
    if cached and now - cached[0] < _SIGHTINGS_TTL:
        return cached[1]
    obs_list = fetch_recent_sightings(lat, lng)
    _SIGHTINGS_CACHE[town] = (now, obs_list)
    return obs_list


def _sighting_date(o):
    """(group key, heading label) for an observation: e.g. ('2026-12-03',
    'December 3'). Today's date shows as 'Today'. Unparseable dates
    fall back to ('', 'Recently')."""
    from datetime import datetime, timezone
    try:
        d = datetime.strptime(o.get("obsDt", "")[:10], "%Y-%m-%d")
        try:
            from zoneinfo import ZoneInfo
            today = datetime.now(ZoneInfo("America/New_York")).date()
        except Exception:
            today = datetime.now(timezone.utc).date()
        label = "Today" if d.date() == today else f"{d.strftime('%B')} {d.day}"
        return (o.get("obsDt", "")[:10], label)
    except (ValueError, TypeError):
        return ("", "Recently")


def _state_icon_html(state):
    """Small state-outline SVG for a sightings line, or '' when unknown."""
    icon = STATE_ICONS.get(state, "")
    if not icon:
        return ""
    return (f'<svg class="state-icon" viewBox="0 0 100 100" aria-hidden="true">'
            f'<path d="{icon}" fill-rule="evenodd"/></svg>')


def _grouped_sightings_html(groups):
    """groups: list of (heading label, [li, ...]) in newest-first order.
    Each date gets one heading, so the date is shown once per group
    instead of repeated on every line."""
    parts = []
    for label, items in groups:
        parts.append(f"<h3>{label}</h3>\n<ul>\n" + "\n".join(items) + "\n</ul>")
    return "\n".join(parts)


def _group_items(obs_list, li_for):
    """Group the first 10 observations by date, newest first. li_for(o)
    builds one <li> without any date in it."""
    groups = {}
    for o in obs_list[:10]:
        key, label = _sighting_date(o)
        groups.setdefault(key, (label, []))[1].append(li_for(o))
    return [(label, items) for label, items in groups.values()]


def sightings_html(town, lat, lng):
    """'Recently spotted near <town>' section, or '' when there is nothing
    to show. Cached 30 minutes per town."""
    import html
    obs_list = _cached_sightings(town, lat, lng)
    if not obs_list:
        return ""

    def li_for(o):
        from datetime import datetime
        count = o.get("howMany") or 1
        noun = "turkeys" if count != 1 else "turkey"
        try:
            d = datetime.strptime(o.get("obsDt", "")[:10], "%Y-%m-%d")
            short = f"{d.strftime('%b')} {d.day}"
        except (ValueError, TypeError):
            short = _sighting_date(o)[1]
        inner = f"<strong>{count}</strong> {noun} &middot; {short}"
        icon_html = _state_icon_html(town.rsplit(", ", 1)[-1])
        sub = o.get("subId")
        if sub:
            href = o.get("url") if o.get("source") == "inaturalist" else f"https://ebird.org/checklist/{sub}"
            return (
                f'<li>{icon_html}<a href="{html.escape(href, quote=True)}" '
                f'target="_blank" rel="noopener">{inner}</a></li>'
            )
        return f"<li>{icon_html}{inner}</li>"

    body = _grouped_sightings_html(_group_items(obs_list, li_for))
    return (
        f'<div class="sightings">\n<h2>Recently spotted near {html.escape(town)}</h2>\n{body}\n'
        f'</div>\n'
    )


def homepage_sightings_html():
    """'Recently spotted' section for the homepage: the latest sightings
    across all town pages, newest first. Same per-town cache as the town
    pages, so a homepage load never refetches a town fetched in the last
    30 minutes. Returns '' when there is nothing to show."""
    import html
    from datetime import datetime

    # Warm the per-town cache in parallel: 26 towns x 2 sources is too
    # slow to fetch one by one on a cold homepage load.
    from concurrent.futures import ThreadPoolExecutor
    towns = [(slug, name, TOWNS[name]) for slug, (name, _d) in TOWN_PAGES.items()]
    with ThreadPoolExecutor(max_workers=8) as pool:
        fetched = list(pool.map(lambda t: _cached_sightings(t[1], t[2][0], t[2][1]), towns))
    results = [(slug, name, obs) for (slug, name, _ll), obs in zip(towns, fetched)]

    all_obs = []
    for slug, name, obs_list in results:
        for o in obs_list:
            all_obs.append((o.get("obsDt", ""), slug, name, o))
    all_obs.sort(key=lambda t: t[0], reverse=True)

    def li_for(entry):
        _dt, slug, name, o = entry
        count = o.get("howMany") or 1
        noun = "turkeys" if count != 1 else "turkey"
        inner = f"<strong>{count}</strong> {noun} &middot; {html.escape(name)}"
        icon_html = _state_icon_html(name.rsplit(", ", 1)[-1])
        sub = o.get("subId")
        if sub:
            href = o.get("url") if o.get("source") == "inaturalist" else f"https://ebird.org/checklist/{sub}"
            return (
                f'<li>{icon_html}<a href="{html.escape(href, quote=True)}" '
                f'target="_blank" rel="noopener">{inner}</a></li>'
            )
        return f"<li>{icon_html}{inner}</li>"

    # Group by date while keeping each observation's town with it.
    grouped = {}
    for entry in all_obs[:10]:
        key, label = _sighting_date(entry[3])
        grouped.setdefault(key, (label, []))[1].append(li_for(entry))
    groups = [(label, items) for label, items in grouped.values()]
    if not groups:
        return ""
    body = _grouped_sightings_html(groups)
    return (
        '<div class="sightings">\n<h2>Recently spotted</h2>\n'
        f"{body}\n"
        '</div>\n'
    )


# eBird obsDt is local time where the bird was seen, with no timezone
# attached, so relative times need each town's timezone to be honest.
_TOWN_TIMEZONES = {
    "Custer, SD": "America/Denver",
}
_STATE_TIMEZONES = {
    "MA": "America/New_York", "NY": "America/New_York",
    "PA": "America/New_York", "NJ": "America/New_York",
    "FL": "America/New_York", "NC": "America/New_York",
    "KY": "America/New_York", "SC": "America/New_York",
    "GA": "America/New_York",
    "IL": "America/Chicago", "MN": "America/Chicago",
    "MO": "America/Chicago", "TX": "America/Chicago",
    "KS": "America/Chicago", "AL": "America/Chicago",
    "WI": "America/Chicago", "SD": "America/Chicago",
    "CO": "America/Denver",
    "MI": "America/Detroit", "UT": "America/Denver",
    "ME": "America/New_York", "OH": "America/New_York",
    "OR": "America/Los_Angeles", "TN": "America/New_York",
    "VT": "America/New_York", "IN": "America/Indiana/Indianapolis",
    "ID": "America/Boise", "VA": "America/New_York",
}


def _relative_seen(town, obs_dt):
    """'12 minutes ago' / '3 hours ago' / '2 days ago' for an eBird
    obsDt ('2026-12-15 09:42', local to the sighting), or '' when the
    time cannot be parsed."""
    from datetime import datetime, timezone
    try:
        from zoneinfo import ZoneInfo
        tz_name = _TOWN_TIMEZONES.get(
            town, _STATE_TIMEZONES.get(town.rsplit(", ", 1)[-1],
                                       "America/New_York"))
        seen = datetime.strptime(obs_dt, "%Y-%m-%d %H:%M").replace(
            tzinfo=ZoneInfo(tz_name))
    except (ValueError, TypeError):
        return ""
    seconds = (datetime.now(timezone.utc) - seen).total_seconds()
    if seconds < 120:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)} minutes ago"
    if seconds < 86400:
        hours = int(seconds // 3600)
        return "1 hour ago" if hours == 1 else f"{hours} hours ago"
    days = int(seconds // 86400)
    return "1 day ago" if days == 1 else f"{days} days ago"


def sighting_popup_html():
    """Homepage popup: a small toast that cycles through the latest
    sightings across all town pages, newest first, e.g. '12 turkeys
    spotted near Madison, WI, 3 hours ago'. Same per-town cache as the
    homepage sightings section. Shows after a few seconds, rotates
    every 7 seconds, and stays gone for the session once dismissed.
    Returns '' when there is nothing to show."""
    all_obs = []
    for slug, (name, _desc) in TOWN_PAGES.items():
        lat, lng = TOWNS[name]
        for o in _cached_sightings(name, lat, lng):
            all_obs.append((o.get("obsDt", ""), slug, name, o))
    all_obs.sort(key=lambda t: t[0], reverse=True)

    items = []
    for obs_dt, slug, name, o in all_obs[:5]:
        when = _relative_seen(name, obs_dt)
        if not when:
            continue
        count = o.get("howMany") or 1
        noun = "turkeys" if count != 1 else "turkey"
        text = f"{count} {noun} spotted near {name}"
        items.append({
            "text": text,
            "when": when,
            "href": f"/{slug}",
        })
    if not items:
        return ""
    data = json.dumps(items)
    return f"""<div class="ta-toast" id="ta-toast" role="status">
<button class="close" id="ta-toast-close" aria-label="Dismiss">&times;</button>
<a id="ta-toast-link" href="/"><span aria-hidden="true">🦃</span> <strong id="ta-toast-text"></strong> <span class="when" id="ta-toast-when"></span></a>
</div>
<script>
(function () {{
  var items = {data};
  try {{ if (sessionStorage.getItem("ta-toast-dismissed")) return; }} catch (e) {{}}
  var toast = document.getElementById("ta-toast");
  var link = document.getElementById("ta-toast-link");
  var text = document.getElementById("ta-toast-text");
  var when = document.getElementById("ta-toast-when");
  var i = 0, timer = null;
  function show() {{
    var item = items[i % items.length];
    text.textContent = item.text;
    when.textContent = "· " + item.when;
    link.href = item.href;
    toast.classList.add("show");
    i += 1;
  }}
  function hide() {{
    toast.classList.remove("show");
    if (timer) clearInterval(timer);
  }}
  document.getElementById("ta-toast-close").addEventListener("click", function () {{
    hide();
    try {{ sessionStorage.setItem("ta-toast-dismissed", "1"); }} catch (e) {{}}
  }});
  setTimeout(function () {{
    show();
    if (items.length > 1) {{
      timer = setInterval(function () {{
        toast.classList.remove("show");
        setTimeout(show, 400);
      }}, 7000);
      setTimeout(hide, 7000 * items.length + 4000);
    }} else {{
      setTimeout(hide, 9000);
    }}
  }}, 4000);
}})();
</script>
"""


ANN_ARBOR_FAQ = [
    ("Where are wild turkeys seen in Ann Arbor, MI?",
     "The University of Michigan says its Saginaw Forest, on the city's west edge about four miles from campus, is home to wild turkeys[1]. They are also a bird to look for at Matthaei Botanical Gardens and Nichols Arboretum[2].",
     [("U-M's Saginaw Forest offers adventure, beauty and escape, The University Record", "https://record.umich.edu/articles/u-ms-saginaw-forest-offers-adventure-beauty-and-escape/"),
      ("The Best Spots to Spot Wildlife With Kids Around Ann Arbor, Ann Arbor Family", "https://annarborfamily.com/feature/the-best-spots-to-spot-wildlife-with-kids-around-ann-arbor/")]),
    ("Why are there so many wild turkeys in Ann Arbor?",
     "Wild turkeys had disappeared from Michigan by the 1950s, after habitat loss and other pressures, so the state released 50 wild turkeys from Pennsylvania in West Michigan during that decade[1]. More birds from Iowa and Missouri were used to establish flocks in southern Michigan in 1983, and Michigan now has about 200,000 wild turkeys, found in parts of every Lower Peninsula county[1].",
     [("Thanksgiving a good time to reflect on wild turkey's comeback, Michigan Department of Natural Resources", "https://content.govdelivery.com/accounts/MIDNR/bulletins/338b9f2")]),
]

SALT_LAKE_CITY_FAQ = [
    ("Where are wild turkeys seen in Salt Lake City, UT?",
     "Several wild turkeys have made themselves at home in Rose Park, on the city's west side, where neighbors photograph them on carports, rooftops, and escorting a postal carrier on their route[1].",
     [("Neighbors rally to protect peacocks and turkeys on Salt Lake City's west side, KSTU", "https://cs.npg.tv/2026/02/11/neighbors-rally-to-protect-peacocks-and-turkeys-on-salt-lake-citys-west-side/")]),
    ("Why are there so many wild turkeys in Salt Lake City?",
     "Wild turkeys were not known in Utah during early European settlement, and the modern population comes from introductions, starting with Merriam's turkeys from Colorado and Arizona stocked in southern Utah in the 1950s[1]. Rio Grande turkeys from Texas followed in 1984, and a large trapping and transplanting program began in 1989[1]. The Utah Division of Wildlife Resources estimated 20,000 to 30,000 wild turkeys statewide in its 2023 management plan[1].",
     [("2023 Utah Wild Turkey Management Plan, Utah Division of Wildlife Resources", "https://wildlife.utah.gov/pdf/uplandgame/turkey/turkey_plan.pdf")]),
]

PORTLAND_FAQ = [
    ("Where are wild turkeys seen in Portland, ME?",
     "Just north of Portland in Falmouth, Maine Audubon's Gilsland Farm Audubon Center tells visitors to look for wild turkey tracks along the Pond Meadow Trail in winter, where the trails pass through meadows and woods along the Presumpscot River estuary[1]. That fits the wider pattern in southern Maine, where wild turkeys are especially common where mature forest meets grassy openings[2].",
     [("Gilsland Farm Audubon Center, Maine Audubon", "https://maineaudubon.org/visit/gilsland-farm/"),
      ("Wild Turkey, Maine Wildlife Park", "https://maine.gov/ifw/wildlife-park/wildlife/wild-turkey")]),
    ("Why are there so many wild turkeys in Portland?",
     "Wild turkeys were wiped out in Maine in the early 1800s, and early return efforts failed until 41 birds from Vermont were released in York and Eliot in 1977 and 1978[1]. As abandoned farmland in York and Cumberland counties grew back into forest, the birds spread, and Maine now estimates a spring population of about 70,000 wild turkeys found in every county[1].",
     [("Wild Turkey, Maine Department of Inland Fisheries and Wildlife", "https://www.maine.gov/ifw/fish-wildlife/wildlife/species-information/birds/wild-turkey.html")]),
]

COLUMBUS_FAQ = [
    ("Where are wild turkeys seen in Columbus, OH?",
     "Blendon Woods Metro Park is the best known spot in the Columbus area, where a park naturalist reported winter flocks of around 30 and estimated at least 125 turkeys in the park[1]. Metro Parks also lists the Blendon Woods nature center feeders, the Thoreau Lake viewing blinds and wooded trails, the Multiuse Trail at Sharon Woods, and the wetlands at Slate Run as top places to see them[1].",
     [("Turkeys at Blendon Woods and other parks are now common, Metro Parks", "https://www.metroparks.net/blog/turkeys-at-blendon-woods-now-common/")]),
    ("Why are there so many wild turkeys in Columbus?",
     "Ohio had no wild turkeys for more than five decades after the last one was killed in Adams County in 1904, until wild birds captured in West Virginia and Kentucky were released in Vinton Furnace State Forest in 1956[1]. Birds were then moved from growing southeast Ohio flocks to other parts of the state, and by 2001 wild turkeys were present in all 88 Ohio counties[1]. Ohio is now estimated to have 160,000 to 180,000 wild turkeys[1].",
     [("Wild turkey reintroduction a conservation success story, The Athens Messenger", "https://www.athensmessenger.com/news/wild-turkey-reintroduction-a-conservation-success-story/article_18e6bb45-429a-4809-88a3-e698f65d1cb2.html")]),
]


KNOXVILLE_FAQ = [
    ("Where are wild turkeys seen in Knoxville, TN?",
     "Wild turkeys may be seen year round at Forks of the River Wildlife Management Area, just past Ijams Nature Center along the Will Skelton Greenway in South Knoxville[1]. They also nest at Seven Islands State Birding Park in eastern Knox County, where trails cross fields and woodland beside the French Broad River[2].",
     [("Forks of the River WMA, Tennessee Wildlife Resources Agency", "https://www.tn.gov/twra/wildlife-management-areas/east-tennessee-r4/forks-of-the-river-wma.html"),
      ("Birding in Tennessee, Audubon", "https://www.audubon.org/magazine/birding-tennessee")]),
    ("Why are there so many wild turkeys in Knoxville?",
     "Tennessee wild turkeys had fallen to birds in only 18 of the state's 95 counties by 1952[1]. Starting in 1951, wildlife teams trapped wild birds from healthy populations and relocated them, releasing nearly 14,000 over five decades and reestablishing populations in every county[1].",
     [("How Wild Turkeys Made a Comeback in Tennessee, Tennessee Wildlife Federation", "https://tnwf.org/how-wild-turkeys-made-a-comeback-in-tennessee/")]),
]

BURLINGTON_FAQ = [
    ("Where are wild turkeys seen in Burlington, VT?",
     "Wild turkeys have been heard and seen in the oak and hickory forest at the Rock Point Area, including woods near the Arms Grant property[1]. The University of Vermont links their presence there to the large number of mast producing oak and hickory trees[1].",
     [("Rock Point Natural History and Ecology, University of Vermont", "https://www.uvm.edu/place/burlingtongeographic/focalplaces/rp-ecology.php")]),
    ("Why are there so many wild turkeys in Burlington?",
     "Wild turkeys disappeared from Vermont in the mid to late 1800s, when forest covered only 25 percent of the state[1]. Vermont Fish and Wildlife stocked 31 wild turkeys in Rutland County in 1969 and 1970, moved groups northward as forest habitat recovered, and estimated the statewide population at close to 50,000 in 2020[1].",
     [("We Can Be Thankful for Vermont Wild Turkeys, Vermont Fish and Wildlife Department", "https://vtfishandwildlife.com/newsroom/we-can-be-thankful-for-vermont%E2%80%99s-wild-turkeys")]),
]

BLOOMINGTON_FAQ = [
    ("Where are wild turkeys seen in Bloomington, IN?",
     "East of Bloomington, Indiana DNR says wild turkeys abound in the forest and forest edges of Brown County State Park[1]. Nearby Yellowwood State Forest also supports wild turkeys in its woodland tracts[2]. Indiana DNR notes that turkeys often feed where trees and fields meet, especially in the morning and early evening[3].",
     [("Brown County State Park Trail Guide, Indiana DNR", "https://www.in.gov/dnr/state-parks/files/brown_co_trail.pdf"),
      ("Yellowwood State Forest Resource Management Guide, Indiana DNR", "https://www.in.gov/dnr/forestry/files/fo-YellowwoodComp10Tract14_100808.pdf"),
      ("Wild Turkey, Indiana DNR", "https://www.in.gov/dnr/fish-and-wildlife/wildlife-resources/animals/wild-turkey/")]),
    ("Why are there so many wild turkeys in Bloomington?",
     "Wild turkeys were extirpated from Indiana in the early 1900s as forest habitat was lost and regulations were lacking[1]. Between 1956 and 2004, Indiana released 2,795 wild trapped turkeys at 185 sites, and the birds are now found in all 92 counties[1].",
     [("Wild Turkey, Indiana DNR", "https://www.in.gov/dnr/fish-and-wildlife/wildlife-resources/animals/wild-turkey/")]),
]

BOISE_FAQ = [
    ("Where are wild turkeys seen in Boise, ID?",
     "Established flocks live in Boise's North End, and the city says several Boise neighborhoods now have urban wild turkeys[1][2]. City officials say abundant food and shelter in urban areas encourage the birds to settle and expand into neighborhood streets and yards[2].",
     [("City of Boise and IDFG Run Wild Turkey Educational Campaign, City of Boise", "https://www.cityofboise.org/news/general/2026/february/city-of-boise-and-idfg-run-wild-turkey-educational-campaign/"),
      ("Urban Wild Turkeys, City of Boise", "https://www.cityofboise.org/residents/urban-wild-turkeys/")]),
    ("Why are there so many wild turkeys in Boise?",
     "Wild turkeys are not native to Idaho and were first introduced to the state in 1961[1]. Merriam, Eastern, Rio Grande, and hybrid turkeys were trapped and released across Idaho through 2008, and birds from those releases still roam the Treasure Valley[1].",
     [("How Turkeys Came to Idaho, City Cast Boise", "https://boise.citycast.fm/urban-almanac/how-wild-turkeys-came-to-idaho")]),
]

CHARLOTTESVILLE_FAQ = [
    ("Where are wild turkeys seen in Charlottesville, VA?",
     "Wild turkeys gather at Ivy Creek Natural Area near Charlottesville, a 215-acre preserve with meadows, forest, and shoreline trails[1]. Farther west in Albemarle County, the Cedar Mountain forest near Sugar Hollow Reservoir and the North Fork Moormans River Trail provides habitat for eastern wild turkeys[2].",
     [("Into the Woods, C-VILLE Weekly", "https://c-ville.com/woods-15-favorite-charlottesville-area-hikes-easy-ease/"),
      ("Shenandoah Borderlands Project, Piedmont Environmental Council", "https://www.pecva.org/resources/publications/piedmont-view/shenandoah-borderlands-project-protects-5000-acres-for-clean-water-habitat-scenic-viewshed/")]),
    ("Why are there so many wild turkeys in Charlottesville?",
     "Habitat change and market pressure caused wild turkeys to disappear from two thirds of Virginia, with statewide numbers probably lowest from 1880 to 1910[1]. From 1955 to 1993, nearly 900 native wild turkeys were trapped and relocated to suitable habitat, and populations are now found throughout Virginia[1].",
     [("History of Wild Turkey in Virginia, Virginia DWR", "https://dwr.virginia.gov/wildlife/turkey/history/")]),
]


EUGENE_FAQ = [
    ("Where are wild turkeys seen in Eugene, OR?",
     "All over town. A Register-Guard report describes rafters of 5 to 20 birds living in home ranges several square miles wide, drawn by Eugene's many embedded city parks, green space, and roosting trees[1]. Flocks fed by people shrink their range to a few acres and can grow far larger[1].",
     [("Why are there so many turkeys in Eugene?, The Register-Guard", "https://www.registerguard.com/story/lifestyle/nature-wildlife/2025/11/25/why-there-are-so-many-turkeys-in-eugene/87380656007/")]),
    ("Why are there so many wild turkeys in Eugene?",
     "Wild turkeys are not native to Oregon. The state first successfully introduced them in 1961, and more than 10,000 have since been transplanted to locations all over Oregon[1]. In Eugene they face few predators, find ample food, and have plenty of green space, and the city's turkey population grew 42 percent from 2012 through 2022[2].",
     [("Wild turkey, Oregon Department of Fish and Wildlife", "https://www.dfw.state.or.us/wildlife/turkey/index.asp"),
      ("Why are there so many turkeys in Eugene?, The Register-Guard", "https://www.registerguard.com/story/lifestyle/nature-wildlife/2025/11/25/why-there-are-so-many-turkeys-in-eugene/87380656007/")]),
]


def town_page_cambridge():
    """The Cambridge, MA programmatic page: the exact live page, with
    Cambridge preselected, Cambridge-specific search tags, Cambridge
    FAQ entries, and recent sightings near Cambridge."""
    return page(
        selected="Cambridge, MA",
        title="Wild Turkey Sightings in Cambridge, MA | Turkey Alert",
        description="Cambridge has some of the boldest urban turkeys in the country. Get a free email alert when a wild turkey is reported near Cambridge, MA.",
        og_description="Get a free email alert when a wild turkey is reported near Cambridge, MA.",
        canonical_url="https://turkeyalert.com/cambridge-ma",
        extra_faq=CAMBRIDGE_FAQ,
        extra_section=sightings_html("Cambridge, MA", 42.3656347, -71.1040018),
        show_faq_heading=False,
        heading="Turkey Alert in Cambridge, MA",
        include_generic_faq=False,
    )


def town_page_staten_island():
    """The Staten Island, NY programmatic page, same pattern as Cambridge."""
    return page(
        selected="Staten Island, NY",
        title="Wild Turkey Sightings in Staten Island, NY | Turkey Alert",
        description="Hundreds of wild turkeys roam Staten Island. Get a free email alert when a wild turkey is reported near Staten Island, NY.",
        og_description="Get a free email alert when a wild turkey is reported near Staten Island, NY.",
        canonical_url="https://turkeyalert.com/staten-island-ny",
        extra_faq=STATEN_ISLAND_FAQ,
        extra_section=sightings_html("Staten Island, NY", 40.5834557, -74.1496048),
        show_faq_heading=False,
        heading="Turkey Alert in Staten Island, NY",
        include_generic_faq=False,
    )


def town_page_rochester():
    """The Rochester, NY programmatic page, same pattern as Cambridge."""
    return page(
        selected="Rochester, NY",
        title="Wild Turkey Sightings in Rochester, NY | Turkey Alert",
        description="Genny the turkey roams Genesee Park in Rochester. Get a free email alert when a wild turkey is reported near Rochester, NY.",
        og_description="Get a free email alert when a wild turkey is reported near Rochester, NY.",
        canonical_url="https://turkeyalert.com/rochester-ny",
        extra_faq=ROCHESTER_FAQ,
        extra_section=sightings_html("Rochester, NY", 43.1572850, -77.6152140),
        show_faq_heading=False,
        heading="Turkey Alert in Rochester, NY",
        include_generic_faq=False,
    )


def town_page_winthrop_harbor():
    """The Winthrop Harbor, IL programmatic page, same pattern as Cambridge."""
    return page(
        selected="Winthrop Harbor, IL",
        title="Wild Turkey Sightings in Winthrop Harbor, IL | Turkey Alert",
        description="Seven wild turkeys locals call the Magnificent Seven strut through Winthrop Harbor. Get a free email alert when a wild turkey is reported near Winthrop Harbor, IL.",
        og_description="Get a free email alert when a wild turkey is reported near Winthrop Harbor, IL.",
        canonical_url="https://turkeyalert.com/winthrop-harbor-il",
        extra_faq=WINTHROP_HARBOR_FAQ,
        extra_section=sightings_html("Winthrop Harbor, IL", 42.4789340, -87.8238485),
        show_faq_heading=False,
        heading="Turkey Alert in Winthrop Harbor, IL",
        include_generic_faq=False,
    )


def town_page_evanston():
    """The Evanston, IL programmatic page, same pattern as Cambridge."""
    return page(
        selected="Evanston, IL",
        title="Wild Turkey Sightings in Evanston, IL | Turkey Alert",
        description="Wild turkeys have been spotted around Evanston. Get a free email alert when a wild turkey is reported near Evanston, IL.",
        og_description="Get a free email alert when a wild turkey is reported near Evanston, IL.",
        canonical_url="https://turkeyalert.com/evanston-il",
        extra_faq=EVANSTON_FAQ,
        extra_section=sightings_html("Evanston, IL", 42.0470043, -87.6846053),
        show_faq_heading=False,
        heading="Turkey Alert in Evanston, IL",
        include_generic_faq=False,
    )


def town_page_beverly():
    """The Beverly, Chicago, IL programmatic page, same pattern as Cambridge."""
    return page(
        selected="Beverly, Chicago, IL",
        title="Wild Turkey Sightings in Beverly, Chicago, IL | Turkey Alert",
        description="Wild turkeys have been spotted in Beverly, Chicago. Get a free email alert when a wild turkey is reported near Beverly, Chicago, IL.",
        og_description="Get a free email alert when a wild turkey is reported near Beverly, Chicago, IL.",
        canonical_url="https://turkeyalert.com/beverly-il",
        extra_faq=BEVERLY_FAQ,
        extra_section=sightings_html("Beverly, Chicago, IL", 41.7181532, -87.6717674),
        show_faq_heading=False,
        heading="Turkey Alert in Beverly, Chicago, IL",
        include_generic_faq=False,
    )


def town_page_south_holland():
    """The South Holland, IL programmatic page, same pattern as Cambridge."""
    return page(
        selected="South Holland, IL",
        title="Wild Turkey Sightings in South Holland, IL | Turkey Alert",
        description="Turkeys roam the woodland clearings around Sand Ridge Nature Center. Get a free email alert when a wild turkey is reported near South Holland, IL.",
        og_description="Get a free email alert when a wild turkey is reported near South Holland, IL.",
        canonical_url="https://turkeyalert.com/south-holland-il",
        extra_faq=SOUTH_HOLLAND_FAQ,
        extra_section=sightings_html("South Holland, IL", 41.6008681, -87.6069894),
        show_faq_heading=False,
        heading="Turkey Alert in South Holland, IL",
        include_generic_faq=False,
    )


def town_page_bull_valley():
    """The Bull Valley, IL programmatic page, same pattern as Cambridge."""
    return page(
        selected="Bull Valley, IL",
        title="Wild Turkey Sightings in Bull Valley, IL | Turkey Alert",
        description="In Bull Valley, the turkeys rule the road. Get a free email alert when a wild turkey is reported near Bull Valley, IL.",
        og_description="Get a free email alert when a wild turkey is reported near Bull Valley, IL.",
        canonical_url="https://turkeyalert.com/bull-valley-il",
        extra_faq=BULL_VALLEY_FAQ,
        extra_section=sightings_html("Bull Valley, IL", 42.3205773, -88.3550887),
        show_faq_heading=False,
        heading="Turkey Alert in Bull Valley, IL",
        include_generic_faq=False,
    )


def town_page_pittsburgh():
    """The Pittsburgh, PA programmatic page, same pattern as Cambridge."""
    return page(
        selected="Pittsburgh, PA",
        title="Wild Turkey Sightings in Pittsburgh, PA | Turkey Alert",
        description="A flock in Pittsburgh's Brighton Heights has been chasing pedestrians. Get a free email alert when a wild turkey is reported near Pittsburgh, PA.",
        og_description="Get a free email alert when a wild turkey is reported near Pittsburgh, PA.",
        canonical_url="https://turkeyalert.com/pittsburgh-pa",
        extra_faq=PITTSBURGH_FAQ,
        extra_section=sightings_html("Pittsburgh, PA", 40.4406968, -80.0025666),
        show_faq_heading=False,
        heading="Turkey Alert in Pittsburgh, PA",
        include_generic_faq=False,
    )


def town_page_minneapolis():
    """The Minneapolis, MN programmatic page, same pattern as Cambridge."""
    return page(
        selected="Minneapolis, MN",
        title="Wild Turkey Sightings in Minneapolis, MN | Turkey Alert",
        description="Wild turkeys roam Minneapolis backyards and streets. Get a free email alert when a wild turkey is reported near Minneapolis, MN.",
        og_description="Get a free email alert when a wild turkey is reported near Minneapolis, MN.",
        canonical_url="https://turkeyalert.com/minneapolis-mn",
        extra_faq=MINNEAPOLIS_FAQ,
        extra_section=sightings_html("Minneapolis, MN", 44.9772995, -93.2654692),
        show_faq_heading=False,
        heading="Turkey Alert in Minneapolis, MN",
        include_generic_faq=False,
    )


def town_page_toms_river():
    """The Toms River, NJ programmatic page, same pattern as Cambridge."""
    return page(
        selected="Toms River, NJ",
        title="Wild Turkey Sightings in Toms River, NJ | Turkey Alert",
        description="A flock of 40 to 60 turkeys roams Holiday City in Toms River. Get a free email alert when a wild turkey is reported near Toms River, NJ.",
        og_description="Get a free email alert when a wild turkey is reported near Toms River, NJ.",
        canonical_url="https://turkeyalert.com/toms-river-nj",
        extra_faq=TOMS_RIVER_FAQ,
        extra_section=sightings_html("Toms River, NJ", 39.9528389, -74.1967410),
        show_faq_heading=False,
        heading="Turkey Alert in Toms River, NJ",
        include_generic_faq=False,
    )


def town_page_ava():
    """The Ava, MO programmatic page, same pattern as Cambridge."""
    return page(
        selected="Ava, MO",
        title="Wild Turkey Sightings in Ava, MO | Turkey Alert",
        description="Ava sits in the Missouri Ozarks at the edge of the Mark Twain National Forest. Get a free email alert when a wild turkey is reported near Ava, MO.",
        og_description="Get a free email alert when a wild turkey is reported near Ava, MO.",
        canonical_url="https://turkeyalert.com/ava-mo",
        extra_faq=AVA_FAQ,
        extra_section=sightings_html("Ava, MO", 36.9519236, -92.6600096),
        show_faq_heading=False,
        heading="Turkey Alert in Ava, MO",
        include_generic_faq=False,
    )


def town_page_springfield():
    """The Springfield, MO programmatic page, same pattern as Cambridge."""
    return page(
        selected="Springfield, MO",
        title="Wild Turkey Sightings in Springfield, MO | Turkey Alert",
        description="Springfield sits in the Missouri Ozarks, with turkeys at the Conservation Nature Center and Wilson's Creek National Battlefield. Get a free email alert when a wild turkey is reported near Springfield, MO.",
        og_description="Get a free email alert when a wild turkey is reported near Springfield, MO.",
        canonical_url="https://turkeyalert.com/springfield-mo",
        extra_faq=SPRINGFIELD_FAQ,
        extra_section=sightings_html("Springfield, MO", 37.2081729, -93.2922715),
        show_faq_heading=False,
        heading="Turkey Alert in Springfield, MO",
        include_generic_faq=False,
    )


def town_page_custer():
    """The Custer, SD programmatic page, same pattern as Cambridge."""
    return page(
        selected="Custer, SD",
        title="Wild Turkey Sightings in Custer, SD | Turkey Alert",
        description="Custer sits in the Black Hills of South Dakota. Get a free email alert when a wild turkey is reported near Custer, SD.",
        og_description="Get a free email alert when a wild turkey is reported near Custer, SD.",
        canonical_url="https://turkeyalert.com/custer-sd",
        extra_faq=CUSTER_FAQ,
        extra_section=sightings_html("Custer, SD", 43.7666510, -103.5988060),
        show_faq_heading=False,
        heading="Turkey Alert in Custer, SD",
        include_generic_faq=False,
    )


def town_page_kerrville():
    """The Kerrville, TX programmatic page, same pattern as Cambridge."""
    return page(
        selected="Kerrville, TX",
        title="Wild Turkey Sightings in Kerrville, TX | Turkey Alert",
        description="Kerrville sits in the Texas Hill Country along the Guadalupe River. Get a free email alert when a wild turkey is reported near Kerrville, TX.",
        og_description="Get a free email alert when a wild turkey is reported near Kerrville, TX.",
        canonical_url="https://turkeyalert.com/kerrville-tx",
        extra_faq=KERRVILLE_FAQ,
        extra_section=sightings_html("Kerrville, TX", 30.0484690, -99.1399464),
        show_faq_heading=False,
        heading="Turkey Alert in Kerrville, TX",
        include_generic_faq=False,
    )


def town_page_ocala():
    """The Ocala, FL programmatic page, same pattern as Cambridge."""
    return page(
        selected="Ocala, FL",
        title="Wild Turkey Sightings in Ocala, FL | Turkey Alert",
        description="Ocala sits next to the Ocala National Forest in central Florida. Get a free email alert when a wild turkey is reported near Ocala, FL.",
        og_description="Get a free email alert when a wild turkey is reported near Ocala, FL.",
        canonical_url="https://turkeyalert.com/ocala-fl",
        extra_faq=OCALA_FAQ,
        extra_section=sightings_html("Ocala, FL", 29.1871986, -82.1400923),
        show_faq_heading=False,
        heading="Turkey Alert in Ocala, FL",
        include_generic_faq=False,
    )


def town_page_kane():
    """The Kane, PA programmatic page, same pattern as Cambridge."""
    return page(
        selected="Kane, PA",
        title="Wild Turkey Sightings in Kane, PA | Turkey Alert",
        description="Kane sits in the Allegheny National Forest in northwest Pennsylvania. Get a free email alert when a wild turkey is reported near Kane, PA.",
        og_description="Get a free email alert when a wild turkey is reported near Kane, PA.",
        canonical_url="https://turkeyalert.com/kane-pa",
        extra_faq=KANE_FAQ,
        extra_section=sightings_html("Kane, PA", 41.6628394, -78.8111427),
        show_faq_heading=False,
        heading="Turkey Alert in Kane, PA",
        include_generic_faq=False,
    )


def town_page_emporia():
    """The Emporia, KS programmatic page, same pattern as Cambridge."""
    return page(
        selected="Emporia, KS",
        title="Wild Turkey Sightings in Emporia, KS | Turkey Alert",
        description="Emporia sits in the Flint Hills of Kansas. Get a free email alert when a wild turkey is reported near Emporia, KS.",
        og_description="Get a free email alert when a wild turkey is reported near Emporia, KS.",
        canonical_url="https://turkeyalert.com/emporia-ks",
        extra_faq=EMPORIA_FAQ,
        extra_section=sightings_html("Emporia, KS", 38.4040054, -96.1816230),
        show_faq_heading=False,
        heading="Turkey Alert in Emporia, KS",
        include_generic_faq=False,
    )


def town_page_talladega():
    """The Talladega, AL programmatic page, same pattern as Cambridge."""
    return page(
        selected="Talladega, AL",
        title="Wild Turkey Sightings in Talladega, AL | Turkey Alert",
        description="Talladega sits next to the Talladega National Forest in Alabama. Get a free email alert when a wild turkey is reported near Talladega, AL.",
        og_description="Get a free email alert when a wild turkey is reported near Talladega, AL.",
        canonical_url="https://turkeyalert.com/talladega-al",
        extra_faq=TALLADEGA_FAQ,
        extra_section=sightings_html("Talladega, AL", 33.4332833, -86.0986310),
        show_faq_heading=False,
        heading="Turkey Alert in Talladega, AL",
        include_generic_faq=False,
    )


def town_page_black_river_falls():
    """The Black River Falls, WI programmatic page, same pattern as Cambridge."""
    return page(
        selected="Black River Falls, WI",
        title="Wild Turkey Sightings in Black River Falls, WI | Turkey Alert",
        description="Black River Falls sits next to the Black River State Forest in Wisconsin. Get a free email alert when a wild turkey is reported near Black River Falls, WI.",
        og_description="Get a free email alert when a wild turkey is reported near Black River Falls, WI.",
        canonical_url="https://turkeyalert.com/black-river-falls-wi",
        extra_faq=BLACK_RIVER_FALLS_FAQ,
        extra_section=sightings_html("Black River Falls, WI", 44.2952152, -90.8484137),
        show_faq_heading=False,
        heading="Turkey Alert in Black River Falls, WI",
        include_generic_faq=False,
    )


def town_page_charlotte():
    """The Charlotte, NC programmatic page, same pattern as Cambridge."""
    return page(
        selected="Charlotte, NC",
        title="Wild Turkey Sightings in Charlotte, NC | Turkey Alert",
        description="Charlotte sits in the North Carolina Piedmont, with turkeys on the north side near Huntersville and Lake Norman. Get a free email alert when a wild turkey is reported near Charlotte, NC.",
        og_description="Get a free email alert when a wild turkey is reported near Charlotte, NC.",
        canonical_url="https://turkeyalert.com/charlotte-nc",
        extra_faq=CHARLOTTE_FAQ,
        extra_section=sightings_html("Charlotte, NC", 35.2271, -80.8431),
        show_faq_heading=False,
        heading="Turkey Alert in Charlotte, NC",
        include_generic_faq=False,
    )


# Shared preview image for town pages: a wild turkey hen in snow,
# U.S. Fish and Wildlife Service photo, public domain. 1280x853.
# Hosted on Wikimedia Commons; the URL is stable (content-addressed).
# Turkey emoji icons as base64 PNGs (Twemoji turkey). Inlined, rather
# than read from .b64 files on disk: the disk read failed on Railway
# (the files are in the repo, but the service does not start in the
# repo directory), so the icons 404'd. The .b64 files are now unused.
FAVICON_PNG = base64.b64decode(
    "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"
    "ae0AAAAASUVORK5CYII="
)
APPLE_TOUCH_ICON_PNG = base64.b64decode(
    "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"
)


OG_IMAGE_TURKEY = "https://upload.wikimedia.org/wikipedia/commons/thumb/c/c1/Wild_turkey_%2854177966947%29.jpg/1280px-Wild_turkey_%2854177966947%29.jpg"


def town_page_louisville():
    """The Louisville, KY programmatic page, same pattern as Charlotte."""
    return page(
        selected="Louisville, KY",
        title="Turkey Alert in Louisville, KY",
        description="Wild turkeys are showing up around Rose Hill in Louisville. Get a free email alert when a wild turkey is reported near Louisville, KY.",
        og_description="Get a free email alert when a wild turkey is reported near Louisville, KY.",
        canonical_url="https://turkeyalert.com/louisville-ky",
        extra_faq=LOUISVILLE_FAQ,
        extra_section=sightings_html("Louisville, KY", 38.25489, -85.76666),
        show_faq_heading=False,
        heading="Turkey Alert in Louisville, KY",
        include_generic_faq=False,
        og_image=OG_IMAGE_TURKEY,
    )


def town_page_fort_collins():
    """The Fort Collins, CO programmatic page, same pattern as Louisville."""
    return page(
        selected="Fort Collins, CO",
        title="Turkey Alert in Fort Collins, CO",
        description="Wild turkeys are showing up around Loveland and Wellington near Fort Collins. Get a free email alert when a wild turkey is reported near Fort Collins, CO.",
        og_description="Get a free email alert when a wild turkey is reported near Fort Collins, CO.",
        canonical_url="https://turkeyalert.com/fort-collins-co",
        extra_faq=FORT_COLLINS_FAQ,
        extra_section=sightings_html("Fort Collins, CO", 40.5853, -105.0844),
        show_faq_heading=False,
        heading="Turkey Alert in Fort Collins, CO",
        include_generic_faq=False,
        og_image=OG_IMAGE_TURKEY,
    )


def town_page_madison():
    """The Madison, WI programmatic page, same pattern as Fort Collins.
    Sample page for the academic citation style: its FAQs carry
    footnote markers and a small numbered Sources list."""
    return page(
        selected="Madison, WI",
        title="Turkey Alert in Madison, WI",
        description="Wild turkeys roam the UW Arboretum and neighborhoods all over Madison. Get a free email alert when a wild turkey is reported near Madison, WI.",
        og_description="Get a free email alert when a wild turkey is reported near Madison, WI.",
        canonical_url="https://turkeyalert.com/madison-wi",
        extra_faq=MADISON_FAQ,
        extra_section=sightings_html("Madison, WI", 43.0747, -89.3842),
        show_faq_heading=False,
        heading="Turkey Alert in Madison, WI",
        include_generic_faq=False,
        og_image=OG_IMAGE_TURKEY,
    )


def town_page_columbia():
    """The Columbia, SC programmatic page, same pattern as Madison."""
    return page(
        selected="Columbia, SC",
        title="Turkey Alert in Columbia, SC",
        description="Wild turkeys roam Congaree National Park just southeast of Columbia. Get a free email alert when a wild turkey is reported near Columbia, SC.",
        og_description="Get a free email alert when a wild turkey is reported near Columbia, SC.",
        canonical_url="https://turkeyalert.com/columbia-sc",
        extra_faq=COLUMBIA_FAQ,
        extra_section=sightings_html("Columbia, SC", 34.0008, -81.0352),
        show_faq_heading=False,
        heading="Turkey Alert in Columbia, SC",
        include_generic_faq=False,
        og_image=OG_IMAGE_TURKEY,
    )


def town_page_roswell():
    """The Roswell, GA programmatic page, same pattern as Columbia."""
    return page(
        selected="Roswell, GA",
        title="Turkey Alert in Roswell, GA",
        description="Wild turkeys roam the Chattahoochee River corridor in Roswell. Get a free email alert when a wild turkey is reported near Roswell, GA.",
        og_description="Get a free email alert when a wild turkey is reported near Roswell, GA.",
        canonical_url="https://turkeyalert.com/roswell-ga",
        extra_faq=ROSWELL_FAQ,
        extra_section=sightings_html("Roswell, GA", 34.0232, -84.3616),
        show_faq_heading=False,
        heading="Turkey Alert in Roswell, GA",
        include_generic_faq=False,
        og_image=OG_IMAGE_TURKEY,
    )



ARVADA_FAQ = [
    ("Where are wild turkeys seen in Arvada, CO?",
     "Wild turkeys turn up in Arvada neighborhoods, parks, and open space along the Front Range. Colorado towns have seen more urban turkey reports in recent years as birds settle into neighborhoods with food, shelter, and roosting trees[1].",
     [("Reconsidering wild turkey reintroduction, The Berthoud Surveyor", "https://berthoudsurveyor.com/reconsidering-wild-turkey-reintroduction/")]),
    ("Why are there wild turkeys in Arvada?",
     "Wild turkeys declined in Colorado from habitat loss, then state wildlife officials trapped, relocated, and reintroduced thousands across the state in the 1980s[1]. Merriam's turkeys are native to the foothills and mountains west of Interstate 25, and turkeys are now found in 53 of Colorado's 64 counties[1].",
     [("Reconsidering wild turkey reintroduction, The Berthoud Surveyor", "https://berthoudsurveyor.com/reconsidering-wild-turkey-reintroduction/")]),
]

NEW_TOWN_PAGES = {
    "ann-arbor-mi": ("Ann Arbor, MI", ANN_ARBOR_FAQ, "Wild turkeys roam Saginaw Forest and the arboretum grounds around Ann Arbor."),
    "salt-lake-city-ut": ("Salt Lake City, UT", SALT_LAKE_CITY_FAQ, "Wild turkeys have made themselves at home in Rose Park, on the west side of Salt Lake City."),
    "portland-me": ("Portland, ME", PORTLAND_FAQ, "Wild turkeys are common where forest meets grassy openings around Portland."),
    "columbus-oh": ("Columbus, OH", COLUMBUS_FAQ, "Wild turkeys flock at Blendon Woods and other Metro Parks around Columbus."),
    "eugene-or": ("Eugene, OR", EUGENE_FAQ, "Wild turkeys roam the parks and neighborhoods all over Eugene."),
    "knoxville-tn": ("Knoxville, TN", KNOXVILLE_FAQ, "Wild turkeys roam Forks of the River and Seven Islands near Knoxville."),
    "burlington-vt": ("Burlington, VT", BURLINGTON_FAQ, "Wild turkeys roam the oak and hickory woods at Rock Point in Burlington."),
    "bloomington-in": ("Bloomington, IN", BLOOMINGTON_FAQ, "Wild turkeys abound in the forests east of Bloomington."),
    "boise-id": ("Boise, ID", BOISE_FAQ, "Established wild turkey flocks live in Boise's North End and other neighborhoods."),
    "charlottesville-va": ("Charlottesville, VA", CHARLOTTESVILLE_FAQ, "Wild turkeys gather at Ivy Creek Natural Area near Charlottesville."),
    "arvada-co": ("Arvada, CO", ARVADA_FAQ, "Wild turkeys roam neighborhoods, parks, and open space around Arvada."),
}


def town_page_new(slug):
    name, faq, lead = NEW_TOWN_PAGES[slug]
    lat, lng = TOWNS[name]
    return page(
        selected=name,
        title=f"Turkey Alert in {name}",
        description=f"{lead} Get a free email alert when a wild turkey is reported near {name}.",
        og_description=f"Get a free email alert when a wild turkey is reported near {name}.",
        canonical_url=f"https://turkeyalert.com/{slug}",
        extra_faq=faq,
        extra_section=sightings_html(name, lat, lng),
        show_faq_heading=False,
        heading=f"Turkey Alert in {name}",
        include_generic_faq=False,
        og_image=OG_IMAGE_TURKEY,
    )

# Towns with a programmatic page: slug -> (display name, one-line description).
# The /towns index lists these; add a town here when its page exists.
TOWN_PAGES = {
    "cambridge-ma": ("Cambridge, MA",
                     "Wild Turkey Sightings in Cambridge, MA"),
    "staten-island-ny": ("Staten Island, NY",
                         "Wild Turkey Sightings in Staten Island, NY"),
    "rochester-ny": ("Rochester, NY",
                     "Wild Turkey Sightings in Rochester, NY"),
    "winthrop-harbor-il": ("Winthrop Harbor, IL",
                           "Wild Turkey Sightings in Winthrop Harbor, IL"),
    "evanston-il": ("Evanston, IL",
                    "Wild Turkey Sightings in Evanston, IL"),
    "beverly-il": ("Beverly, Chicago, IL",
                   "Wild Turkey Sightings in Beverly, Chicago, IL"),
    "south-holland-il": ("South Holland, IL",
                         "Wild Turkey Sightings in South Holland, IL"),
    "bull-valley-il": ("Bull Valley, IL",
                       "Wild Turkey Sightings in Bull Valley, IL"),
    "pittsburgh-pa": ("Pittsburgh, PA",
                      "Wild Turkey Sightings in Pittsburgh, PA"),
    "minneapolis-mn": ("Minneapolis, MN",
                       "Wild Turkey Sightings in Minneapolis, MN"),
    "toms-river-nj": ("Toms River, NJ",
                      "Wild Turkey Sightings in Toms River, NJ"),
    "ava-mo": ("Ava, MO",
               "Wild Turkey Sightings in Ava, MO"),
    "springfield-mo": ("Springfield, MO",
                       "Wild Turkey Sightings in Springfield, MO"),
    "custer-sd": ("Custer, SD",
                  "Wild Turkey Sightings in Custer, SD"),
    "kerrville-tx": ("Kerrville, TX",
                     "Wild Turkey Sightings in Kerrville, TX"),
    "ocala-fl": ("Ocala, FL",
                 "Wild Turkey Sightings in Ocala, FL"),
    "kane-pa": ("Kane, PA",
                "Wild Turkey Sightings in Kane, PA"),
    "emporia-ks": ("Emporia, KS",
                   "Wild Turkey Sightings in Emporia, KS"),
    "talladega-al": ("Talladega, AL",
                     "Wild Turkey Sightings in Talladega, AL"),
    "black-river-falls-wi": ("Black River Falls, WI",
                             "Wild Turkey Sightings in Black River Falls, WI"),
    "charlotte-nc": ("Charlotte, NC",
                     "Wild Turkey Sightings in Charlotte, NC"),
    "louisville-ky": ("Louisville, KY",
                      "Wild Turkey Sightings in Louisville, KY"),
    "fort-collins-co": ("Fort Collins, CO",
                        "Wild Turkey Sightings in Fort Collins, CO"),
    "madison-wi": ("Madison, WI",
                   "Wild Turkey Sightings in Madison, WI"),
    "columbia-sc": ("Columbia, SC",
                    "Wild Turkey Sightings in Columbia, SC"),
    "roswell-ga": ("Roswell, GA",
                   "Wild Turkey Sightings in Roswell, GA"),
    "ann-arbor-mi": ("Ann Arbor, MI",
                     "Wild Turkey Sightings in Ann Arbor, MI"),
    "salt-lake-city-ut": ("Salt Lake City, UT",
                     "Wild Turkey Sightings in Salt Lake City, UT"),
    "portland-me": ("Portland, ME",
                     "Wild Turkey Sightings in Portland, ME"),
    "columbus-oh": ("Columbus, OH",
                     "Wild Turkey Sightings in Columbus, OH"),
    "eugene-or": ("Eugene, OR",
                     "Wild Turkey Sightings in Eugene, OR"),
    "knoxville-tn": ("Knoxville, TN",
                     "Wild Turkey Sightings in Knoxville, TN"),
    "burlington-vt": ("Burlington, VT",
                     "Wild Turkey Sightings in Burlington, VT"),
    "bloomington-in": ("Bloomington, IN",
                     "Wild Turkey Sightings in Bloomington, IN"),
    "boise-id": ("Boise, ID",
                     "Wild Turkey Sightings in Boise, ID"),
    "charlottesville-va": ("Charlottesville, VA",
                     "Wild Turkey Sightings in Charlottesville, VA"),
    "arvada-co": ("Arvada, CO",
                     "Wild Turkey Sightings in Arvada, CO"),
}

# Small state-outline icons for the /towns index, generated from
# PublicaMundi us-states.json GeoJSON (one path per state, 100x100 box).
STATE_ICONS = {
    "MA": "M70.7,32.1L73.3,32.5L74.3,37.0L73.1,40.7L69.0,44.1L68.9,48.0L74.6,48.6L77.9,52.7L77.4,55.9L80.2,56.8L80.5,59.7L87.7,62.3L96.0,59.9L94.2,63.4L81.9,66.5L77.4,66.7L74.7,64.3L70.5,65.0L70.3,66.8L65.5,67.9L63.5,63.3L62.8,62.4L60.2,60.6L58.7,54.5L54.9,54.5L48.0,54.8L15.7,54.0L4.6,53.7L4.0,52.7L10.2,35.7L31.1,36.2L61.0,37.0L63.8,34.6L70.7,32.1Z",
    "NY": "M81.1,23.2L81.2,25.7L80.5,27.9L81.7,30.1L81.3,32.4L80.0,34.8L81.0,38.1L80.3,39.1L82.3,41.1L81.9,49.4L82.0,50.4L79.1,58.3L79.4,58.8L78.6,67.9L79.4,68.8L76.5,70.2L77.3,71.5L82.5,72.5L83.5,71.8L87.9,71.8L90.1,71.4L93.8,69.5L94.1,70.9L96.0,71.5L91.6,73.2L82.3,75.9L78.4,76.4L75.9,76.3L74.0,76.9L72.9,74.9L74.4,71.4L70.4,69.7L64.8,67.1L64.3,66.2L62.5,66.1L60.3,64.1L60.6,62.3L59.1,60.9L58.2,61.0L56.9,59.4L4.0,59.4L4.0,56.3L11.4,52.7L12.5,51.1L14.9,50.0L14.0,47.9L13.0,47.5L12.3,44.2L19.3,42.9L25.6,42.9L28.1,43.3L30.8,44.6L32.5,44.0L37.7,44.1L40.8,43.3L44.2,41.1L46.4,41.0L46.4,37.7L47.5,35.8L44.8,34.5L45.4,33.0L50.2,31.0L52.0,29.2L57.8,25.2L63.3,23.1L71.4,23.5L81.1,23.2Z",
    "IL": "M31.0,4.0L61.9,4.3L78.3,4.3L77.7,7.5L80.3,11.2L82.9,17.3L82.8,56.6L81.0,59.6L83.1,63.2L83.4,66.1L81.3,68.5L80.7,70.7L77.7,74.2L75.8,74.5L76.3,76.6L75.0,77.4L74.0,81.3L74.5,82.4L72.3,84.8L73.9,87.7L67.1,89.3L66.4,91.0L68.0,93.2L65.9,94.5L59.8,92.0L57.8,92.2L55.3,95.1L56.1,96.0L53.5,95.8L49.7,91.1L51.1,90.0L49.7,86.8L49.7,84.2L44.3,80.7L42.5,81.0L40.7,78.9L35.8,75.5L35.9,72.8L38.7,68.6L38.2,67.0L39.9,65.0L37.5,63.8L33.9,63.1L31.9,64.6L30.7,63.6L29.6,58.2L24.0,54.6L18.9,50.3L16.8,45.2L16.6,41.8L18.1,39.5L18.4,36.5L23.0,34.6L23.5,32.1L25.7,30.4L25.9,27.5L23.2,25.2L24.3,22.2L30.8,21.4L36.0,19.3L36.5,16.8L38.7,15.7L39.3,12.5L38.9,10.4L35.1,8.7L34.7,7.0L31.0,4.0Z",
    "PA": "M15.9,30.1L15.9,34.1L85.5,34.1L87.3,36.3L88.5,36.2L90.4,38.0L90.0,40.3L92.9,43.0L95.3,43.1L96.0,44.2L93.9,45.4L93.1,47.1L89.1,50.4L90.4,52.0L88.0,54.8L88.1,56.6L90.1,57.1L90.3,59.1L94.8,62.3L94.0,63.7L89.2,66.3L88.9,67.5L84.7,68.8L81.5,68.4L78.8,70.1L20.4,70.1L4.0,70.1L4.0,55.7L4.0,34.5L6.9,33.6L15.9,29.9Z",
    "MN": "M67.0,46.8L66.1,46.3L63.6,47.3L63.6,54.4L62.9,55.2L59.5,56.2L56.7,58.7L56.5,60.5L57.9,60.6L59.4,62.1L58.0,64.0L58.3,66.0L57.4,70.5L60.6,72.6L63.1,72.8L64.4,74.2L68.1,75.5L68.7,77.1L72.1,79.1L74.0,79.6L76.3,82.2L76.0,84.2L76.7,85.5L74.8,85.5L13.4,85.5L13.4,63.8L10.6,62.4L8.5,60.1L11.8,57.5L12.1,56.2L11.6,51.3L10.2,50.1L9.2,47.4L9.4,44.2L8.9,43.6L8.5,35.9L6.1,31.8L5.2,29.5L4.8,24.6L5.6,22.9L4.0,19.1L29.1,19.1L29.1,14.5L31.5,14.6L33.1,15.5L34.6,21.8L35.9,22.5L39.9,22.7L40.3,23.3L45.0,23.6L45.5,24.9L49.5,24.6L49.5,24.1L52.6,23.4L55.3,23.7L58.4,24.7L59.3,25.9L61.1,25.8L62.7,28.5L63.5,27.4L66.5,26.8L67.1,28.0L70.7,28.8L70.7,29.8L72.4,30.7L76.1,30.2L78.3,29.0L81.2,28.3L82.3,30.1L84.4,29.7L86.8,30.1L89.6,29.8L92.9,31.3L96.0,31.1L95.7,31.7L91.7,33.3L86.1,34.4L82.4,35.7L77.2,38.8L75.0,40.7L71.5,42.9L66.1,45.8L67.0,46.8Z",
    "NJ": "M69.3,12.5L82.3,18.1L77.6,29.3L71.2,31.9L67.8,37.9L78.4,40.8L79.3,45.3L74.6,66.2L62.5,81.7L54.6,86.2L47.6,96.0L43.9,89.6L32.6,86.4L18.8,77.9L17.9,72.1L17.7,71.3L19.9,69.2L23.5,64.5L33.9,61.3L34.6,58.3L46.5,51.9L48.4,48.5L37.3,40.6L36.9,35.7L32.0,34.5L31.6,30.0L37.5,23.2L34.3,19.1L44.1,11.0L46.3,6.8L51.4,4.0L69.3,12.5Z",
    "MO": "M58.5,18.1L60.0,18.0L62.8,20.8L64.3,21.2L63.1,23.2L63.3,26.0L65.0,30.3L69.3,33.9L73.9,36.8L74.8,41.4L75.9,42.2L77.5,40.9L80.5,41.5L82.5,42.5L81.1,44.2L81.5,45.5L79.1,49.1L79.1,51.3L83.2,54.1L84.7,55.9L86.2,55.6L90.7,58.5L90.7,60.7L91.8,63.3L90.7,64.2L93.8,68.2L96.0,68.3L94.9,74.0L92.8,73.4L92.0,75.1L91.1,75.1L90.4,75.1L90.5,78.5L87.7,82.0L78.8,82.0L81.0,79.4L83.1,77.8L81.9,75.1L21.9,75.0L20.0,75.0L20.0,68.1L20.0,38.2L17.1,37.5L14.9,34.2L13.1,32.9L16.2,28.8L11.7,27.8L10.4,26.5L7.0,22.8L4.0,18.4L19.7,18.6L38.8,18.4L58.5,18.1Z",
    "SD": "M4.1,29.1L94.5,29.3L94.2,30.7L90.9,33.2L93.0,35.6L95.8,36.9L95.8,58.6L94.2,58.9L94.9,59.9L94.5,62.0L96.0,63.2L95.1,64.0L94.7,66.4L93.6,68.2L95.9,70.9L93.7,70.5L92.9,68.8L86.5,66.6L80.9,66.6L79.1,66.3L77.7,67.5L71.5,65.3L71.1,64.7L33.3,64.7L12.9,64.6L4.1,64.6L4.0,40.6L4.1,29.1Z",
    "TX": "M37.9,12.8L50.6,12.8L50.6,26.4L51.1,26.3L52.7,27.6L53.6,27.4L55.8,27.5L56.3,28.8L57.7,28.8L59.2,29.4L60.6,29.3L61.2,29.9L62.1,29.2L63.4,29.5L64.0,30.3L65.0,30.4L65.5,31.4L66.8,30.4L68.4,31.0L69.0,31.6L69.8,31.3L70.4,32.2L72.2,30.6L72.7,31.4L74.2,31.4L75.7,31.9L76.2,32.5L77.6,31.4L79.1,31.1L79.8,31.5L81.4,30.8L83.6,31.2L84.1,30.6L85.9,31.3L86.6,32.1L89.3,32.9L90.0,33.5L91.4,33.2L92.4,33.5L92.4,37.2L92.4,44.4L93.9,45.9L94.0,47.5L95.9,50.3L96.0,51.8L95.3,53.6L94.6,54.3L94.8,55.3L94.3,56.0L94.8,57.4L93.2,59.9L93.8,60.6L92.7,60.6L89.0,61.6L87.7,61.0L87.5,59.9L86.6,60.7L85.9,60.5L85.6,61.5L86.3,61.9L86.4,63.2L85.1,64.6L83.0,66.3L78.8,68.2L78.3,67.9L77.1,68.3L75.3,68.2L74.5,67.3L74.0,67.5L75.8,69.3L74.5,69.9L73.2,69.6L73.0,70.8L71.5,72.1L69.8,74.5L68.8,77.1L68.0,76.9L67.8,77.8L68.6,77.6L68.3,79.4L67.7,79.5L67.7,80.5L68.3,81.1L68.5,83.2L69.3,84.0L69.5,85.3L70.1,86.5L68.0,87.2L67.1,86.3L65.4,86.0L63.2,86.0L61.4,84.9L59.9,84.8L58.9,83.8L57.4,83.5L56.4,82.7L55.7,80.5L54.5,79.3L54.6,78.2L54.1,77.0L54.2,76.0L53.4,74.9L52.6,74.8L51.4,73.8L51.1,72.5L50.0,71.4L48.5,70.4L47.8,68.3L47.1,67.7L46.2,66.1L45.9,64.7L45.0,63.7L43.5,62.8L43.1,62.2L41.8,61.6L40.7,60.1L37.6,59.8L35.8,59.8L34.2,59.3L33.8,60.0L32.2,60.3L30.9,61.7L30.1,64.1L29.7,64.1L28.7,65.5L27.6,65.5L25.9,64.4L21.5,62.7L20.7,61.8L19.0,60.9L17.8,58.9L17.7,57.1L16.5,55.6L16.3,54.4L15.5,53.6L12.8,52.4L11.3,50.8L10.1,50.2L8.8,48.8L7.1,48.1L5.8,46.2L4.8,45.9L4.0,45.0L4.2,44.4L29.1,44.4L29.1,37.3L29.2,30.2L29.3,12.8L37.9,12.8Z",
    "FL": "M29.9,14.5L35.8,14.4L37.5,17.9L54.0,18.7L69.6,19.6L70.1,22.2L71.6,22.2L72.1,19.7L71.7,17.5L72.8,16.5L75.6,17.5L78.9,18.0L79.6,23.2L81.2,29.1L84.7,36.9L90.0,45.2L89.2,45.8L89.5,49.6L91.8,53.9L95.3,62.6L96.0,65.3L95.9,68.1L94.6,78.1L93.5,78.3L92.3,81.4L92.7,82.4L90.4,84.7L89.4,84.1L87.2,85.1L83.3,85.6L82.2,84.3L82.7,82.5L80.0,77.1L77.9,76.1L76.0,76.8L74.6,73.9L74.2,71.4L71.7,68.7L71.1,66.9L71.5,64.3L70.1,63.9L70.4,65.4L69.2,65.8L65.3,59.2L63.8,57.6L67.4,52.7L65.0,53.0L63.5,54.5L61.9,52.1L64.0,45.5L64.4,40.0L62.9,38.7L62.5,36.9L60.1,36.5L57.4,33.6L55.2,32.4L55.1,30.6L53.6,29.9L52.3,27.9L47.7,25.3L43.6,25.9L43.8,27.7L42.5,27.4L37.5,29.7L32.1,30.2L32.2,28.9L31.0,27.3L24.7,23.7L20.2,22.2L16.1,21.8L12.7,22.0L5.4,23.2L7.2,21.4L6.3,20.4L6.7,18.4L4.0,16.1L4.4,14.5L29.9,14.5Z",
    "KS": "M5.8,31.4L87.4,31.4L88.6,32.6L92.6,33.5L89.8,37.1L91.4,38.3L93.4,41.2L96.0,41.8L95.9,68.5L28.3,68.5L4.1,68.6L4.0,31.4L5.8,31.4Z",
    "AL": "M36.9,4.0L70.8,4.3L74.2,21.0L78.9,45.4L81.2,50.8L83.3,53.9L82.4,55.8L84.7,57.0L81.4,59.4L81.5,61.9L79.8,65.2L81.7,71.0L80.3,76.1L82.4,81.4L72.9,81.5L32.2,81.5L31.6,84.0L35.9,87.7L35.2,90.9L36.6,92.5L33.8,95.4L31.1,96.0L26.3,92.8L25.7,88.1L24.2,87.5L22.4,91.1L21.8,94.6L16.8,93.7L15.3,64.1L19.8,27.3L22.5,6.1L20.5,4.1L36.9,4.0Z",
    "WI": "M42.8,21.0L45.7,22.0L47.5,24.7L63.6,27.8L70.4,30.2L72.4,29.6L79.1,31.2L80.9,33.2L84.2,35.1L84.0,37.8L82.6,40.0L86.3,40.3L84.8,42.6L87.2,44.2L86.6,46.1L83.6,46.4L81.0,50.0L80.1,52.5L81.9,53.0L84.3,51.3L86.9,48.2L90.1,47.0L92.7,43.1L96.0,42.2L95.7,44.3L93.5,46.2L89.1,52.7L87.9,56.3L88.0,58.9L86.4,59.8L84.9,63.3L85.4,66.3L84.0,68.3L82.1,73.2L82.6,77.1L84.5,80.5L83.9,85.1L68.4,85.1L39.3,84.8L38.2,82.8L32.6,81.0L31.4,78.5L30.9,75.0L32.7,73.1L30.4,71.6L30.2,69.2L29.4,67.4L29.8,64.9L26.8,61.5L24.3,60.9L19.8,58.2L19.1,56.2L14.2,54.4L12.6,52.7L9.3,52.5L5.2,49.6L6.3,43.8L6.0,41.2L7.8,38.8L5.8,36.8L4.0,36.6L4.3,34.4L7.9,31.0L12.3,29.7L13.3,28.8L13.3,19.5L16.5,18.2L17.7,18.9L21.2,19.1L32.1,16.4L36.2,14.9L37.6,16.0L35.4,18.1L40.6,20.8L42.8,21.0Z",
    "NC": "M39.7,35.6L47.0,35.8L55.4,35.9L94.4,35.7L95.6,40.0L92.6,39.6L88.6,40.8L88.0,41.4L85.6,41.5L85.8,42.3L88.7,41.8L92.3,41.7L93.4,42.7L95.3,42.3L96.0,44.9L95.4,46.1L94.1,46.2L91.4,48.9L87.8,49.0L87.2,50.8L88.7,52.6L90.0,53.0L87.7,55.9L85.8,55.6L82.4,55.9L80.0,56.5L76.3,58.6L73.4,61.3L71.9,64.7L69.6,63.9L65.8,64.6L53.7,54.4L41.7,54.2L41.8,53.0L40.2,51.2L39.1,51.8L39.0,50.7L25.8,50.2L22.9,50.6L20.6,51.6L16.9,52.3L11.5,52.5L4.0,52.4L4.3,49.9L6.4,49.7L7.2,47.9L9.9,46.3L12.8,46.3L15.4,44.6L18.2,44.1L20.5,41.7L22.0,41.0L22.3,42.0L26.5,40.0L28.4,40.4L29.8,38.4L31.8,37.8L32.2,35.3L39.7,35.6Z",
    "KY": "M72.1,38.0L74.9,39.7L76.9,38.8L81.5,39.8L82.9,38.6L84.6,38.2L85.2,40.3L86.6,40.6L88.3,42.3L87.9,46.0L89.4,48.4L91.4,50.2L92.0,51.6L94.4,53.0L96.0,53.2L91.3,56.6L86.7,58.4L86.7,59.3L84.9,60.1L84.8,61.2L82.4,61.7L81.6,63.1L75.0,64.8L64.2,64.9L55.0,64.5L52.6,64.6L38.9,64.1L23.3,64.4L20.6,63.9L20.8,66.1L5.5,66.0L4.0,66.1L4.7,64.5L6.5,65.1L7.5,60.1L6.9,59.4L8.8,57.2L10.2,57.1L14.8,59.0L16.3,58.0L15.2,56.4L15.6,55.1L20.7,53.9L19.6,51.8L21.2,50.0L22.3,48.8L25.4,48.7L26.5,47.8L27.5,48.7L29.2,48.3L32.3,50.1L33.3,48.8L36.4,47.6L37.2,48.8L40.0,48.4L39.8,47.0L42.5,45.5L43.0,46.9L45.7,48.0L47.2,47.2L48.3,44.1L50.5,43.5L51.3,41.9L53.4,40.9L53.2,38.5L56.4,39.0L58.7,37.9L60.9,37.8L59.9,34.4L60.8,33.9L65.6,33.9L68.1,36.5L68.3,37.6L72.1,38.0Z",
    "CO": "M18.9,23.7L47.7,23.8L69.6,23.7L95.9,23.7L95.9,36.9L96.0,76.3L83.4,76.2L65.9,76.3L32.7,76.3L25.5,76.2L4.2,76.2L4.2,60.9L4.0,59.5L4.1,48.3L4.1,23.8L18.9,23.7Z",
    "SC": "M15.0,22.2L19.1,20.4L24.4,19.6L48.0,20.6L48.1,22.6L50.1,21.4L53.0,24.7L52.7,26.9L74.3,27.2L96.0,45.5L92.6,46.4L88.4,49.6L84.3,54.5L83.6,58.5L80.4,61.7L76.0,61.7L75.1,64.0L70.6,66.5L68.1,69.2L64.1,70.4L59.8,73.3L59.3,74.7L55.4,76.3L51.1,80.4L46.6,78.7L46.5,75.4L43.5,70.3L40.9,68.9L40.7,64.8L39.4,61.7L34.2,58.7L30.9,55.1L31.1,52.9L25.9,49.7L23.4,46.1L19.0,43.7L16.0,39.7L15.3,37.5L12.4,33.3L10.4,33.6L4.0,29.5L4.3,27.5L8.4,23.4L15.0,22.2Z",
    "MI": "M41.5,65.6L39.4,64.3L40.7,62.4L37.5,62.1L38.8,60.3L38.9,58.0L36.2,56.4L34.6,54.7L29.0,53.4L27.2,53.8L21.6,51.9L7.9,49.2L6.5,46.9L4.0,46.1L9.2,44.7L11.5,43.1L17.3,42.5L21.1,40.5L22.8,40.5L24.3,39.1L28.4,37.1L30.5,35.4L33.6,34.4L36.6,35.3L31.4,39.4L30.1,40.7L30.2,43.2L32.8,41.3L37.3,41.6L40.9,42.9L44.1,46.6L45.8,47.2L49.2,46.6L50.0,47.4L53.3,47.9L60.4,44.8L64.1,44.5L69.1,44.7L72.4,43.6L74.9,43.6L75.5,47.3L78.1,47.8L80.7,47.2L81.8,48.1L83.5,47.0L87.4,46.6L87.4,51.3L89.2,53.2L91.8,53.7L92.1,52.4L94.6,52.4L96.0,53.8L94.8,54.8L87.6,54.0L84.1,54.5L80.3,52.9L79.2,54.4L79.7,55.6L78.1,55.3L75.6,53.5L71.3,52.4L69.1,52.4L67.0,54.1L63.5,54.5L59.8,54.2L58.2,54.9L57.9,56.4L53.7,57.6L54.0,55.8L52.1,55.5L51.4,57.3L48.4,57.4L47.0,58.2L45.0,61.3L41.2,65.3L41.5,65.6Z",
    "UT": "M38.6,4.2L59.2,4.1L59.2,22.5L95.9,22.5L95.8,56.9L95.7,72.5L96.0,74.5L96.0,95.9L69.2,95.8L4.0,95.9L4.1,4.2L38.6,4.2Z",
    "ME": "M15.0,96.0L12.5,94.5L12.9,92.5L9.5,90.0L8.2,62.6L7.1,49.1L16.2,46.2L14.7,44.7L18.1,41.5L21.7,40.0L21.0,38.8L24.3,36.8L23.3,33.2L25.3,27.7L28.5,25.9L29.8,20.0L45.9,4.0L49.7,4.7L49.9,8.6L52.7,10.0L59.4,7.7L63.7,7.7L66.6,6.2L72.5,9.5L75.9,12.2L76.1,35.7L75.7,41.3L82.9,42.8L81.9,45.2L83.7,47.5L82.2,49.5L85.2,52.7L89.1,52.1L92.9,59.5L88.5,62.8L86.0,61.6L83.9,63.8L81.0,63.3L80.6,65.2L76.7,65.0L70.5,69.5L69.1,66.4L66.9,66.1L67.9,69.5L63.1,71.1L62.0,68.4L59.7,69.8L54.3,69.8L54.2,66.7L51.0,67.4L51.5,69.6L48.6,74.1L49.1,75.4L45.3,77.9L41.4,77.0L39.1,79.6L35.9,80.0L33.2,82.2L30.0,81.7L29.1,79.4L24.4,83.1L25.7,85.4L22.3,86.2L22.0,88.1L18.1,90.5L15.0,96.0Z",
    "OH": "M96.0,12.0L96.0,40.7L92.8,41.9L94.4,44.2L94.2,47.5L91.3,52.6L89.3,60.5L81.0,67.4L78.3,68.3L76.0,66.9L73.5,70.0L71.0,69.9L68.3,74.0L68.9,76.4L66.7,78.4L63.5,75.1L59.6,80.3L60.6,83.6L58.0,84.7L57.2,87.6L51.6,88.0L48.7,85.1L46.2,84.5L45.3,80.9L42.2,81.6L39.9,83.7L31.8,82.1L28.4,83.6L23.6,80.6L16.9,79.8L16.5,78.0L12.2,73.5L4.0,73.5L4.4,43.6L4.2,18.1L33.2,17.2L41.5,20.2L44.3,21.9L46.4,20.3L51.1,23.7L54.0,24.7L64.0,21.9L69.9,22.5L76.2,18.5L85.5,14.7L96.0,12.0L96.0,12.0Z",
    "OR": "M19.3,26.7L20.3,26.6L22.7,27.8L23.8,29.1L24.4,32.6L30.2,33.8L35.2,32.0L38.3,31.8L41.9,32.4L42.3,33.2L48.5,31.6L50.0,32.1L53.4,31.8L56.2,30.7L61.2,29.7L65.7,29.4L67.3,28.7L90.8,28.8L92.4,30.7L95.1,31.5L96.0,33.1L93.6,36.4L92.9,38.4L91.6,39.8L91.8,40.8L90.6,42.5L89.5,42.9L87.2,46.9L88.0,48.5L90.1,48.7L91.1,49.6L89.6,53.4L89.6,74.2L70.6,74.3L55.8,74.2L44.0,74.2L28.7,74.0L19.0,74.1L7.9,74.2L6.2,72.9L5.4,69.2L5.6,66.6L4.0,64.6L5.1,62.8L5.9,59.7L7.6,56.5L8.4,53.6L9.6,44.0L9.4,42.6L10.5,38.4L11.0,32.6L10.4,29.3L10.9,27.4L15.5,25.7L17.5,27.0L19.3,26.7Z",
    "TN": "M28.1,42.9L27.9,41.0L30.2,41.4L43.6,41.2L55.4,41.6L57.5,41.5L65.5,41.9L74.6,42.0L74.8,41.8L96.0,41.9L95.5,44.4L93.5,45.0L92.2,46.9L90.3,46.5L86.1,48.6L85.8,47.5L84.3,48.2L82.0,50.6L79.2,51.2L76.6,52.8L73.7,52.9L71.1,54.5L70.3,56.2L68.2,56.5L67.9,59.0L54.1,59.0L35.5,58.8L26.5,58.9L23.6,58.9L4.0,58.9L5.1,58.6L6.1,56.7L5.9,54.2L7.9,52.4L8.3,50.8L9.8,50.2L10.2,48.2L12.3,45.5L12.2,42.9L12.8,42.9L13.5,42.9L14.8,42.8L28.1,42.9Z",
    "VT": "M88.7,4.0L89.2,8.0L83.6,14.6L87.4,21.2L80.8,28.0L67.3,31.8L67.5,41.7L64.0,45.0L60.5,54.1L53.4,62.0L50.3,79.0L50.8,84.7L47.2,87.0L46.8,92.9L50.3,96.0L17.7,95.3L17.2,91.8L18.6,64.0L12.2,57.4L14.4,54.1L10.8,43.1L15.5,34.9L16.6,27.2L12.8,19.9L15.0,12.4L14.6,4.0L56.3,4.4L88.7,4.0Z",
    "IN": "M60.2,4.0L87.6,4.0L87.6,5.5L87.8,33.2L87.4,65.5L85.6,66.6L87.5,72.9L83.4,73.0L79.1,75.2L73.2,74.2L73.4,78.7L69.5,80.6L68.0,83.6L63.9,84.7L61.7,90.5L59.1,92.1L53.9,89.9L53.0,87.2L47.9,90.2L48.3,92.7L43.1,93.6L41.6,91.3L35.7,93.6L33.8,96.0L28.0,92.6L24.9,93.3L22.9,91.7L21.0,93.3L15.2,93.6L13.0,95.7L12.2,94.2L13.6,88.8L15.4,87.6L14.8,84.7L17.5,84.3L21.6,79.4L22.4,76.3L25.3,73.0L24.9,69.0L22.0,64.0L24.6,59.8L24.7,5.1L27.0,6.7L34.1,6.7L40.9,4.0L60.2,4.0Z",
    "ID": "M25.0,4.0L25.0,17.5L29.2,21.1L29.3,24.7L31.8,26.3L34.5,26.9L34.8,27.8L39.7,31.3L40.3,32.8L43.7,34.1L43.8,35.0L47.7,34.9L45.8,39.8L45.4,42.9L46.8,44.9L44.4,46.4L45.4,47.7L44.7,49.2L47.5,50.5L50.8,48.7L52.1,47.3L54.4,48.6L54.1,49.7L55.4,52.2L57.5,54.9L59.1,55.8L59.0,58.3L60.5,59.4L63.3,59.5L65.0,63.8L66.5,64.5L67.9,63.3L72.0,63.3L75.0,62.2L76.8,62.8L79.9,62.3L80.5,63.0L83.2,62.5L86.2,59.7L88.3,62.0L90.7,63.4L90.7,95.9L76.0,96.0L51.3,96.0L12.1,95.9L12.1,71.9L13.9,67.6L12.8,66.5L10.3,66.3L9.3,64.5L12.0,59.8L13.4,59.4L14.7,57.4L14.5,56.2L16.0,54.6L16.8,52.3L19.5,48.5L18.5,46.7L15.4,45.7L13.6,43.5L13.5,41.2L11.8,38.9L12.0,37.8L11.9,20.3L12.1,4.0L25.0,4.0Z",
    "VA": "M66.8,32.8L72.9,36.7L74.2,34.4L76.0,34.6L77.3,35.6L77.3,37.3L79.7,37.9L81.3,39.0L82.2,40.7L81.2,42.6L79.7,43.1L78.8,44.8L79.3,46.0L82.5,45.6L83.1,47.5L87.2,48.3L88.4,49.7L91.7,51.4L90.2,54.6L91.5,57.2L89.9,58.5L89.7,59.9L91.2,60.8L89.6,62.3L87.2,60.4L86.6,61.0L88.7,62.4L94.5,62.7L96.0,67.1L53.1,67.2L43.8,67.2L35.8,67.0L27.5,66.7L4.0,66.5L10.3,64.8L11.1,63.6L13.4,63.1L13.5,62.1L15.2,61.3L15.2,60.4L19.6,58.7L24.1,55.5L23.9,56.5L25.5,58.5L27.5,59.4L29.0,59.4L31.2,57.8L32.9,59.0L35.9,58.4L41.3,56.1L41.7,56.8L43.8,55.8L43.8,53.7L45.1,51.8L47.3,50.1L48.2,47.9L50.5,45.7L51.5,43.0L53.5,44.6L55.4,45.2L56.6,44.2L59.1,40.0L60.6,41.0L66.1,36.2L66.8,32.8Z",
    "GA": "M52.7,4.7L48.5,8.9L48.2,10.9L54.7,15.1L56.7,14.8L59.7,19.0L60.4,21.3L63.4,25.3L67.9,27.8L70.5,31.4L75.7,34.7L75.5,37.0L78.9,40.6L84.2,43.6L85.4,46.8L85.6,51.0L88.3,52.3L91.4,57.6L91.5,60.9L96.0,62.6L91.2,69.2L90.3,72.6L88.3,75.6L88.1,78.7L86.0,80.1L85.1,88.4L79.8,87.7L75.3,86.1L73.5,87.6L74.2,91.2L73.4,95.1L71.0,95.3L70.1,91.1L45.1,89.6L18.4,88.3L15.7,82.7L13.6,77.3L15.0,72.2L13.1,66.3L14.8,63.0L14.7,60.6L18.0,58.1L15.7,56.9L16.6,55.0L14.5,51.9L12.2,46.5L7.4,21.8L4.0,5.1L29.1,5.0L42.7,5.1L52.7,4.7Z",
}


def towns_index():
    """Simple index of the town pages, same look as the signup page."""
    import html
    items = ""
    for slug, (name, _desc) in sorted(TOWN_PAGES.items(), key=lambda kv: kv[1][0]):
        state = name.rsplit(", ", 1)[-1]
        icon = STATE_ICONS.get(state, "")
        items += (f'<li><svg class="state-icon" viewBox="0 0 100 100" aria-hidden="true">'
                  f'<path d="{icon}" fill-rule="evenodd"/></svg>'
                  f'<a href="/{html.escape(slug)}">{html.escape(name)}</a></li>\n')
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Towns | Turkey Alert</title>
<meta name="description" content="Turkey Alert town pages: wild turkey sightings and free email alerts for towns where the birds roam.">
<meta name="robots" content="index, follow">
<link rel="canonical" href="https://turkeyalert.com/towns">
<meta name="theme-color" content="#8a5a2b">
<script async src="https://scripts.simpleanalyticscdn.com/latest.js"></script>
{ANALYTICS_JS}
<link rel="icon" href="data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 100 100%22><text y=%22.9em%22 font-size=%2290%22>🦃</text></svg>">
<link rel="icon" type="image/png" sizes="64x64" href="/favicon.png">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<link href="https://api.fontshare.com/v2/css?f[]=switzer@400,700&display=swap" rel="stylesheet">
<link href="https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;600;700&display=swap" rel="stylesheet">
<style>
body {{ font-family: 'DM Sans', system-ui, sans-serif; font-size: 18px; line-height: 28px; color: #282220; background: #faf6ef; margin: 0; padding: 48px 16px; }}
.card {{ max-width: 560px; margin: 0 auto; background: #fffdf8; border: 1px solid #e8ddd0; border-radius: 20px; padding: 32px 28px; box-shadow: 0 8px 30px rgba(40, 34, 32, 0.08); }}
h1 {{ font-family: 'Switzer', Arial, sans-serif; font-size: 34px; line-height: 1.1; letter-spacing: -0.5px; margin: 12px 0 8px; }}
h1 .turkey {{ font-size: 44px; display: block; margin-bottom: 4px; }}
p {{ margin: 0 0 8px; }}
.note {{ color: #6b6560; font-size: 14px; line-height: 1.5; }}
ul {{ margin: 16px 0 0; padding-left: 0; list-style: none; }}
li {{ margin: 12px 0; display: flex; align-items: center; gap: 10px; }}
.state-icon {{ width: 30px; height: 30px; flex-shrink: 0; fill: #8a5a2b; }}
a {{ color: #8a5a2b; font-weight: 700; }}
h2 {{ font-family: 'Switzer', Arial, sans-serif; font-size: 20px; margin: 24px 0 4px; }}
.madeby {{ color: #6b6560; font-size: 13px; line-height: 1.6; text-align: center; margin: 24px 0 0; }}
.madeby a {{ color: #8a5a2b; }}
</style></head>
<body>
<div class="card">
<h1><span class="turkey">🦃</span>Turkey Alert by Town</h1>
<p>Wild turkey sighting pages for towns where the birds roam. New here? Start with the <a href="/blog">Turkey Alert blog</a>.</p>
<ul>
{items}</ul>
<p class="madeby"><a href="/">Home</a> &middot; <a href="/towns">Towns</a> &middot; <a href="/blog">Blog</a> &middot; <a href="/whats-new">What&rsquo;s new</a> &middot; <a href="/about">About</a></p>
</div>
</body></html>
"""


# What's new entries, newest first: (date, [notes]).
WHATS_NEW = [
    ("December 28, 2026", [
        "New on the blog: why do wild turkeys gobble? What the call means, how far it carries, and why a slamming car door can set one off.",
    ]),
    ("December 16, 2026", [
        "Better coverage in quiet areas. Alerts now check iNaturalist as well as eBird, and where reports are sparse your radius widens so rural towns still hear about turkeys.",
        "New blog. First three articles: turkey watching clubs to join in the USA, how to attract wild turkeys to your property, and where wild turkeys sleep at night. Find it in the footer.",
    ]),
    ("December 10, 2026", [
        "New homepage. Sign up with a town or ZIP code first, then your email, with the 10 most recent sightings and a state outline next to each one.",
        "Town pages now come with the town already selected, and the hero says 'near' that town.",
        "Sightings from today now say 'Today' instead of the date.",
        "Signup now requires a town or ZIP code, so an empty signup no longer defaults to a town.",
        "New About page. The footer is now just Home, Towns, What's new, and About.",
        "New turkey favicon.",
    ]),
    ("December 9, 2026", [
        "This What's new page was added, with a link in the footer.",
    ]),
    ("December 7, 2026", [
        "Sources on every town page. Each town page now cites its sources under its answers, so you can see where the local turkey history comes from.",
    ]),
    ("December 6, 2026", [
        "Town pages now show the 10 newest sightings instead of 5.",
    ]),
    ("December 1, 2026", [
        "Sign up with a ZIP code. Type a ZIP code instead of a town and alerts work the same way.",
    ]),
    ("November 30, 2026", [
        "Turkey Alert launches. Free email alerts when a wild turkey is reported near your town.",
    ]),
]


def whats_new():
    """What's new page, same look as the towns index."""
    items = ""
    for date, notes in WHATS_NEW:
        items += f"<h2>{date}</h2>\n<ul>\n"
        for note in notes:
            items += f"<li>{note}</li>\n"
        items += "</ul>\n"
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>What's new | Turkey Alert</title>
<meta name="description" content="What's new in Turkey Alert: new town pages, better alert emails, and other recent changes.">
<meta name="robots" content="index, follow">
<link rel="canonical" href="https://turkeyalert.com/whats-new">
<meta name="theme-color" content="#8a5a2b">
<link rel="icon" href="data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 100 100%22><text y=%22.9em%22 font-size=%2290%22>🦃</text></svg>">
<link rel="icon" type="image/png" sizes="64x64" href="/favicon.png">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<link href="https://api.fontshare.com/v2/css?f[]=switzer@400,700&display=swap" rel="stylesheet">
<link href="https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;600;700&display=swap" rel="stylesheet">
<style>
body {{ font-family: 'DM Sans', system-ui, sans-serif; font-size: 18px; line-height: 28px; color: #282220; background: #faf6ef; margin: 0; padding: 48px 16px; }}
.card {{ max-width: 560px; margin: 0 auto; background: #fffdf8; border: 1px solid #e8ddd0; border-radius: 20px; padding: 32px 28px; box-shadow: 0 8px 30px rgba(40, 34, 32, 0.08); }}
h1 {{ font-family: 'Switzer', Arial, sans-serif; font-size: 34px; line-height: 1.1; letter-spacing: -0.5px; margin: 12px 0 8px; }}
h1 .turkey {{ font-size: 44px; display: block; margin-bottom: 4px; }}
p {{ margin: 0 0 8px; }}
h2 {{ font-family: 'Switzer', Arial, sans-serif; font-size: 20px; margin: 24px 0 4px; }}
ul {{ margin: 4px 0 0; padding-left: 20px; }}
li {{ margin: 6px 0; font-size: 16px; line-height: 1.5; }}
a {{ color: #8a5a2b; font-weight: 700; }}
.madeby {{ color: #6b6560; font-size: 13px; line-height: 1.6; text-align: center; margin: 24px 0 0; }}
.madeby a {{ color: #8a5a2b; }}
</style></head>
<body>
<div class="card">
<h1><span class="turkey">🦃</span>What's new</h1>
<p>What changed in Turkey Alert, newest first.</p>
{items}
<p class="madeby"><a href="/">Home</a> &middot; <a href="/towns">Towns</a> &middot; <a href="/blog">Blog</a> &middot; <a href="/whats-new">What&rsquo;s new</a> &middot; <a href="/about">About</a></p>
</div>
</body></html>
"""


def about():
    """About page, same look as the towns index and what's new."""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>About | Turkey Alert</title>
<meta name="description" content="The alerts run on sightings that people share on eBird and iNaturalist, so the more people post, the better it works. Turkey Alert is free, and there is nothing for sale here.">
<meta name="robots" content="index, follow">
<link rel="canonical" href="https://turkeyalert.com/about">
<meta name="theme-color" content="#8a5a2b">
<link rel="icon" href="data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 100 100%22><text y=%22.9em%22 font-size=%2290%22>🦃</text></svg>">
<link rel="icon" type="image/png" sizes="64x64" href="/favicon.png">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<link href="https://api.fontshare.com/v2/css?f[]=switzer@400,700&display=swap" rel="stylesheet">
<link href="https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;600;700&display=swap" rel="stylesheet">
<style>
body {{ font-family: 'DM Sans', system-ui, sans-serif; font-size: 18px; line-height: 28px; color: #282220; background: #faf6ef; margin: 0; padding: 48px 16px; }}
.card {{ max-width: 560px; margin: 0 auto; background: #fffdf8; border: 1px solid #e8ddd0; border-radius: 20px; padding: 32px 28px; box-shadow: 0 8px 30px rgba(40, 34, 32, 0.08); }}
h1 {{ font-family: 'Switzer', Arial, sans-serif; font-size: 34px; line-height: 1.1; letter-spacing: -0.5px; margin: 12px 0 8px; }}
h1 .turkey {{ font-size: 44px; display: block; margin-bottom: 4px; }}
p {{ margin: 0 0 12px; }}
a {{ color: #8a5a2b; font-weight: 700; }}
.attribution {{ color: #282220; font-size: 18px; line-height: 28px; text-align: left; margin: 0 0 12px; }}
.attribution a {{ color: #8a5a2b; }}
.madeby {{ color: #6b6560; font-size: 13px; line-height: 1.6; text-align: center; margin: 24px 0 0; }}
.madeby a {{ color: #8a5a2b; }}
</style></head>
<body>
<div class="card">
<h1><span class="turkey">🦃</span>About Turkey Alert</h1>
<p>The alerts run on sightings that people share on eBird and iNaturalist, so the more people post, the better it works. Turkey Alert is free, and there is nothing for sale here.</p>
{EBIRD_ATTRIBUTION_HTML}
<p>Made by <a href="https://www.danstaub.com">Dan Staub</a>. Questions, or a turkey story worth telling? <a href="mailto:dan@danstaub.com">Get in touch</a>.</p>
<p class="madeby"><a href="/">Home</a> &middot; <a href="/towns">Towns</a> &middot; <a href="/blog">Blog</a> &middot; <a href="/whats-new">What&rsquo;s new</a> &middot; <a href="/about">About</a></p>
</div>
</body></html>
"""



# Blog (Dec 16, 2026): three articles, same card look as the rest of
# the site. Articles link to town pages and to each other so search
# engines and readers can move around the site.
BLOG_POSTS = [
    {
        "slug": "why-do-wild-turkeys-gobble",
        "title": "Why do wild turkeys gobble?",
        "date": "December 28, 2026",
        "date_iso": "2026-12-28",
        "summary": "A gobble is a male turkey advertising himself: come find me, hens, and back off, rival males. It can carry up to a mile, and a slamming car door can set one off.",
        "description": "Wild turkeys gobble to attract hens and warn off rival males. Only males gobble, the call can carry up to a mile, and sudden loud noises can trigger a shock gobble.",
        "body": """
<p><strong>Short answer:</strong> a gobble is a male wild turkey advertising himself. It tells hens where he is and tells rival males to keep their distance, all in one loud, wobbly blast[1].</p>
<p>It is the sound most people know, even if they have never seen the bird making it. That is by design. A gobble can be heard up to a mile away[2][3], which is a lot of advertising for a bird standing in the woods.</p>
<h2>Who gobbles, and who does not?</h2>
<p>Males do the gobbling. Cornell Lab puts it plainly: courting males gobble to attract females and warn competing males[1]. Hens answer with a quieter set of calls, mostly yelps, clucks, and cuts[4].</p>
<p>So if you hear a full gobble rolling across a field near <a href="/charlotte-nc">Charlotte, NC</a> or <a href="/madison-wi">Madison, WI</a>, you are almost certainly listening to a male, even if he is hidden behind a tree line.</p>
<h2>When do wild turkeys gobble most?</h2>
<p>Spring is peak gobble season, when males are courting. MassWildlife describes males strutting and gobbling to attract females in forest clearings and open fields, puffing up, fanning their tails, and dragging their wings as they strut[5]. Cornell Lab adds the close-up soundtrack: soft hums and chump sounds while the tail is fanned and the wings are lowered[1].</p>
<p>Early morning is prime listening time. Males often gobble from the roost before flying down, which is why a dawn walk can sound like the whole woods is answering itself. Our post on <a href="/blog/where-do-wild-turkeys-sleep">where wild turkeys sleep at night</a> explains where that morning chorus starts, and <a href="/blog/can-wild-turkeys-fly">can wild turkeys fly?</a> covers the glide down that follows.</p>
<h2>Why do turkeys gobble at car doors and owls?</h2>
<p>Because in courting season the trigger is set very light. Mississippi State University Extension notes that turkeys will gobble at just about anything: owls, crows, planes, trains, and even automobiles[6]. A sudden loud noise can pull a reflexive answer called a shock gobble.</p>
<p>It sounds funny, and it is, but it also gives the male away. One gobble can set off another male nearby, and a quiet morning near <a href="/louisville-ky">Louisville, KY</a> or <a href="/cambridge-ma">Cambridge, MA</a> can turn into a call-and-response across the neighborhood.</p>
<h2>How far can a gobble carry?</h2>
<p>Up to about a mile, according to Maine and SUNY-ESF sources[2][3]. Open fields, calm air, and a male up in a roost tree help the sound travel. Wind, thick leaves, and traffic noise shrink that range fast, so a gobble that sounds close may still be several streets away.</p>
<p>Want a heads-up when turkeys are reported near your town, so you know where to listen at dawn? <a href="/">Get a free Turkey Alert</a> and we will email you when a flock is spotted nearby.</p>
""",
        "sources": [
            ("Cornell Lab of Ornithology, All About Birds: Wild Turkey Life History",
             "https://www.allaboutbirds.org/guide/wild_turkey/lifehistory"),
            ("Maine Department of Agriculture, Conservation and Forestry: Turkeys",
             "https://www.maine.gov/dacf/php/gotpests/othercritters/turkeys.htm"),
            ("SUNY College of Environmental Science and Forestry: Return of the Wild Turkey",
             "https://www.esf.edu/eis/eis-wild-turkey.php"),
            ("MassWildlife: Identifying female and male turkeys in the spring",
             "https://www.mass.gov/info-details/identifying-female-and-male-turkeys-in-the-spring"),
            ("MassWildlife: Where do turkeys gobble?",
             "https://www.mass.gov/news/where-do-turkeys-gobble"),
            ("Mississippi State University Extension: Unlocking the Language of the Wild Turkey",
             "https://4h.extension.msstate.edu/sites/default/files/2024-02/P3250_web.pdf"),
        ],
        "faq": [
            ("Why do wild turkeys gobble?",
             "Males gobble to attract hens and warn rival males away. It is a long-distance advertisement that says where the male is and that he is ready to court."),
            ("Do female wild turkeys gobble?",
             "No. Gobbling is a male call. Hens mostly yelp, cluck, and cut, which are quieter calls for keeping in touch with the flock."),
            ("How far away can you hear a turkey gobble?",
             "Up to about a mile in good conditions, especially on a calm morning. Wind, thick foliage, and traffic noise can cut that range down a lot."),
            ("Why did a turkey gobble at a loud noise?",
             "That is a shock gobble. In courting season males are primed to answer sudden loud sounds like an owl hoot, a crow call, or a slamming car door."),
        ],
    },
    {
        "slug": "can-wild-turkeys-fly",
        "title": "Can wild turkeys fly? Yes, a flying turkey can hit 55 mph",
        "date": "December 21, 2026",
        "date_iso": "2026-12-21",
        "summary": "Yes, turkeys can fly, and fast. A flying turkey bursts off the ground at up to about 55 mph, mostly to reach roost trees at night or escape danger.",
        "description": "Yes, turkeys can fly. A flying wild turkey bursts off the ground at up to 55 mph, flies high into roost trees at night, and can cover more than a mile. Farm turkeys cannot.",
        "body": """
<p><strong>Short answer:</strong> yes, and fast. Wild turkeys fly in powerful short bursts, up to about 55 mph, then glide. They just prefer to walk or run most of the time[1][2].</p>
<p>If you have only seen turkeys strutting across a field, flight sounds made up. Then one bursts off the ground with huge wingbeats, clears the trees, and sails away. It is loud, a little clumsy at liftoff, and completely real.</p>
<h2>How fast and how far can wild turkeys fly?</h2>
<p>State wildlife agencies put wild turkey flight at up to 55 mph over short distances[2][3]. Most flights are brief: up into a tree, across a clearing or creek, or away from a predator, ending in a long glide. Flights of more than a mile have been reported, but that is the exception, not the commute[3].</p>
<p>On the ground they are no slouch either, running up to about 25 mph[1]. Running is usually plan A. Flight is the emergency exit, and the nightly trip upstairs.</p>
<h2>How high can a flying turkey go?</h2>
<p>High enough to sleep in tall trees, which is as high as a turkey usually needs to go. Nobody has a clean maximum altitude for a turkey in open air, but researchers have measured the trees they choose: Rio Grande turkeys in Texas and Kansas used roost trees averaging about 45 feet tall, and hens in Oregon used trees averaging about 108 feet[5].</p>
<p>They rarely fly straight to the top in one shot. A flying turkey aims for the lower limbs first, lands with a lot of flapping, then hops and flutters branch by branch up to the spot it wants[4][5]. It looks clumsy. It works every night.</p>
<h2>Why do wild turkeys fly up into trees at night?</h2>
<p>Safety. Turkeys see poorly in the dark, and the ground at night belongs to coyotes, bobcats, and raccoons. A high branch puts a sleeping flock out of easy reach, so at sundown they fly up and settle in together[4]. Our post on <a href="/blog/where-do-wild-turkeys-sleep">where wild turkeys sleep at night</a> covers the whole roosting routine, and <a href="/blog/why-do-wild-turkeys-gobble">why wild turkeys gobble</a> explains the dawn chorus that starts from those same branches.</p>
<h2>When do wild turkeys fly?</h2>
<p>Every night, for starters. At sundown a flock flies into the lower limbs of a big tree, then works branch by branch up to a high roost spot, where it sleeps out of reach of ground predators[4]. In the morning the birds glide back down, call to regroup, and start feeding. Our post on <a href="/blog/where-do-wild-turkeys-sleep">where wild turkeys sleep at night</a> walks through the whole routine.</p>
<p>That dusk fly-up is the easiest flight to watch. Towns with mature tree canopy, from <a href="/charlotte-nc">Charlotte, NC</a> to <a href="/madison-wi">Madison, WI</a> to <a href="/pittsburgh-pa">Pittsburgh, PA</a>, can have turkeys crossing over rooftops as light fades.</p>
<h2>Can baby turkeys fly?</h2>
<p>Sooner than you would guess. Poults hatch unable to fly and sleep on the ground under their mother, but within about two to three weeks they can fly, and from then on they roost in trees at night beside her[6]. For a bird that size, that is a fast start.</p>
<p>That first flight matters. The ground weeks are the most dangerous of a poult's life, so getting up into a low branch, even a wobbly one, is a real survival upgrade.</p>
<h2>Why can farm turkeys not fly?</h2>
<p>Breeding. Farm turkeys have been selected for much larger breast muscles and shorter legs than their wild cousins, which makes them too heavy to get off the ground[3]. A wild turkey is slimmer, longer legged, and built to run first and fly when it counts. If you want wild ones visiting, our guide to <a href="/blog/how-to-get-turkeys-to-your-backyard">how to attract wild turkeys to your property</a> covers food, cover, and patience.</p>
<p>Want to know when a flock is reported near your town, so you can catch the evening fly-up yourself? <a href="/">Get a free Turkey Alert</a> and we will email you when turkeys are spotted nearby.</p>
""",
        "sources": [
            ("National Park Service: Wild Turkey Species Spotlight",
             "https://www.nps.gov/articles/netn-species-spotlight-wild-turkey.htm"),
            ("New York State Department of Environmental Conservation: Wild Turkey",
             "https://extapps.dec.ny.gov/docs/administration_pdf/turkey.pdf"),
            ("South Carolina Department of Natural Resources: The Difference Between Wild and Domestic Turkeys",
             "https://www.dnr.sc.gov/news/2019/nov/nov25_turkeys.php"),
            ("Cornell Lab of Ornithology, All About Birds: Wild Turkey Life History",
             "https://www.allaboutbirds.org/guide/wild_turkey/lifehistory"),
            ("Cornell Lab of Ornithology, Birds of the World: Wild Turkey (roost tree heights)",
             "https://birdsoftheworld.org/bow/species/wiltur/cur/introduction"),
            ("New York State Department of Environmental Conservation: Wild Turkey (poults fly at two to three weeks)",
             "https://dec.ny.gov/nature/animals-fish-plants/wild-turkey"),
        ],
        "faq": [
            ("Can wild turkeys really fly?",
             "Yes. Wild turkeys fly in fast, short bursts, mostly to reach roost trees at night or escape danger. They spend most of the day walking and feeding on the ground."),
            ("How fast can a wild turkey fly?",
             "Up to about 55 mph in a short burst, according to the National Park Service and state wildlife agencies."),
            ("How far can a wild turkey fly?",
             "Usually a short hop to a tree, across a clearing, or away from danger. Longer flights of more than a mile have been reported, but they are not the norm."),
            ("Why can farm turkeys not fly?",
             "Farm turkeys have been bred for much larger breast muscles and shorter legs than wild turkeys, which leaves them too heavy to get airborne."),
            ("How high can wild turkeys fly?",
             "High enough to roost in tall trees. Studied roost trees averaged about 45 feet tall for Rio Grande turkeys and about 108 feet for hens in Oregon. Turkeys fly to the lower limbs first, then work branch by branch to the top."),
            ("Can baby turkeys fly?",
             "Not at first. Poults sleep on the ground under their mother, then can fly at about two to three weeks old and start roosting in trees beside her."),
        ],
    },
    {
        "slug": "turkey-watching-clubs",
        "title": "What are the best turkey watching clubs to join in the USA?",
        "summary": "Six real clubs and communities for people who want to watch wild turkeys with other people, from local Audubon walks to Cornell Lab online courses.",
        "description": "Six turkey watching clubs and birding communities to join in the USA: local Audubon chapters, Cornell Lab Bird Academy, eBird, the American Birding Association, state bird clubs, and NWTF chapters.",
        "body": """
<p><strong>Short answer:</strong> start with your local Audubon chapter for guided walks, take a Cornell Lab Bird Academy course at your own pace, and use eBird year-round to see where turkeys were reported near you.</p>
<p>There is no single national club just for watching wild turkeys. The good news is turkeys are big, social, and hard to miss once you know where a flock likes to feed, so general birding groups are great at finding them. Here are six worth joining, labeled by what each does best instead of ranked.</p>
<h2>Quick picks</h2>
<ul>
<li><strong>Best first step:</strong> your local Audubon chapter, for beginner friendly bird walks near home.</li>
<li><strong>Best learn-from-home option:</strong> Cornell Lab Bird Academy, self-paced online courses.</li>
<li><strong>Best free tool:</strong> eBird, to see recent turkey reports and log your own.</li>
<li><strong>Best for going deeper:</strong> the American Birding Association.</li>
<li><strong>Best local knowledge:</strong> your state bird club.</li>
<li><strong>Most turkey focused:</strong> a National Wild Turkey Federation chapter, for habitat and conservation work.</li>
</ul>
<h2>1. Your local Audubon chapter</h2>
<p><strong>Best for:</strong> beginners who want a person next to them saying "there, by the oak."</p>
<p><strong>Standout features:</strong> regular guided bird walks, monthly talks, and local leaders who know which fields and park edges your town's flock uses. Chapters exist all over the country, and walks are usually open to non-members, so you can try one before joining anything.</p>
<p><strong>Keep in mind:</strong> quality varies by chapter. Check the events calendar before you commit.</p>
<p><a href="https://www.audubon.org/about/audubon-near-you?state=MO" target="_blank" rel="noopener">Find your local Audubon chapter</a></p>
<h2>2. Cornell Lab Bird Academy</h2>
<p><strong>Best for:</strong> learning identification and bird sounds from home, on your own schedule.</p>
<p><strong>Standout features:</strong> self-paced online courses from the Cornell Lab of Ornithology, with no deadline to finish, covering bird identification by size, shape, color, and pattern, plus birding by ear[1]. Courses run all year, so you can start the week you get curious and keep going as long as it stays fun.</p>
<p><strong>Keep in mind:</strong> it is a classroom, not a club. Pair it with a local chapter walk to practice what you learn with real birds and real people.</p>
<p><a href="https://academy.allaboutbirds.org/product/basics-of-bird-id/" target="_blank" rel="noopener">Cornell Lab Bird Academy courses</a></p>
<h2>3. eBird and the Cornell Lab community</h2>
<p><strong>Best for:</strong> seeing where turkeys were reported this week, anywhere in the country.</p>
<p><strong>Standout features:</strong> a free Cornell Lab account lets you explore sightings, submit your own checklists, and take a free essentials course[2]. This is the same sighting data Turkey Alert runs on, so a report you post near <a href="/charlotte-nc">Charlotte, NC</a> or <a href="/madison-wi">Madison, WI</a> can be the one that alerts a neighbor.</p>
<p><strong>Keep in mind:</strong> it is a community of data more than a club with meetings. Pair it with a local group for the social side.</p>
<p><a href="http://support.ebird.org/en/support/solutions/articles/48001158707" target="_blank" rel="noopener">Get started with eBird</a></p>
<h2>4. American Birding Association</h2>
<p><strong>Best for:</strong> birders who want to level up identification and meet people beyond their town.</p>
<p><strong>Standout features:</strong> Birding magazine, an online community, community weekends in birdy places, and a directory of birding clubs by state[3]. Digital membership starts at $30 a year[3].</p>
<p><strong>Keep in mind:</strong> it is national, so it will not tell you which <a href="/louisville-ky">Louisville, KY</a> park the flock crossed yesterday. That is what local chapters are for.</p>
<p><a href="https://www.aba.org/membership/" target="_blank" rel="noopener">American Birding Association membership</a></p>
<h2>5. Your state bird club</h2>
<p><strong>Best for:</strong> deep local knowledge and weekend field trips.</p>
<p><strong>Standout features:</strong> most states have an ornithological society or bird club with meetings, field trips, and publications. The Carolina Bird Club, for example, meets three times a year around North and South Carolina with guided field trips[4]. The ABA directory lists clubs state by state[5].</p>
<p><strong>Keep in mind:</strong> some clubs lean scientific. Read a recent newsletter to check the vibe.</p>
<p><a href="https://www.aba.org/birding-clubs-organizations/" target="_blank" rel="noopener">Birding clubs and organizations by state</a></p>
<h2>6. National Wild Turkey Federation chapters</h2>
<p><strong>Best for:</strong> people who want to help turkey habitat, not just watch.</p>
<p><strong>Standout features:</strong> local chapters run conservation projects, habitat work, and community events, and the chapter finder is the first step to getting involved[6]. Nobody knows turkey country like the people restoring it.</p>
<p><strong>Keep in mind:</strong> the focus is conservation and habitat work more than guided watching walks, so pair it with an Audubon chapter if watching is your main goal.</p>
<p><a href="https://www.nwtf.org/chapters" target="_blank" rel="noopener">Find an NWTF chapter</a></p>
<h2>Which club should you join first?</h2>
<p>Join the one that meets closest to your house. Turkey watching is a local habit: the flock near <a href="/roswell-ga">Roswell, GA</a> will not help you in <a href="/fort-collins-co">Fort Collins, CO</a>. One guided walk teaches you the local roost trees, field edges, and oak stands faster than a month of solo wandering.</p>
<p>Then keep the habit going between walks. Read <a href="/blog/how-to-get-turkeys-to-your-backyard">how to attract wild turkeys to your property</a>, learn <a href="/blog/where-do-wild-turkeys-sleep">where wild turkeys sleep at night</a>, and <a href="/">get a free email alert</a> when a turkey is reported near your town.</p>
""",
        "sources": [
            ("Cornell Lab of Ornithology, Bird Academy: Basics of Bird ID",
             "https://academy.allaboutbirds.org/product/basics-of-bird-id/"),
            ("Cornell Lab of Ornithology: Get started with eBird",
             "http://support.ebird.org/en/support/solutions/articles/48001158707"),
            ("American Birding Association: Membership",
             "https://www.aba.org/membership/"),
            ("Carolina Bird Club: Meetings",
             "https://www.carolinabirdclub.org/meetings/"),
            ("American Birding Association: Birding Clubs and Organizations",
             "https://www.aba.org/birding-clubs-organizations/"),
            ("National Wild Turkey Federation: Find a Chapter",
             "https://www.nwtf.org/chapters"),
        ],
        "faq": [
            ("Is there a club just for watching wild turkeys?",
             "Not really at the national level. Local Audubon chapters and state bird clubs run the walks, eBird tracks the sightings, and NWTF chapters do the habitat work. Together they cover turkey watching well."),
            ("Are turkey watching clubs free to join?",
             "Some are. eBird is free, and some Bird Academy courses are free too. Audubon chapter walks are often open to non-members, and paid memberships like the American Birding Association start around $30 a year."),
            ("When is the best time of year to watch wild turkeys with a club?",
             "Every season has something: winter, when flocks are biggest and leaves are off the trees, and spring, when males display. A local chapter walk is a great first outing any time of year."),
            ("What should I bring to my first bird walk?",
             "Binoculars if you have them, comfortable shoes, and layers. Leaders often have loaner binoculars, and nobody expects you to identify anything on day one."),
        ],
    },
    {
        "slug": "how-to-get-turkeys-to-your-backyard",
        "title": "How to attract wild turkeys to your property and backyard",
        "summary": "Oak trees, open ground, water, and patience attract wild turkeys to your property. Hand feeding does the opposite of helping, and here is why.",
        "description": "How to attract wild turkeys to your property: oak and mast trees, native plants, open ground, water, and roost trees, and why wildlife agencies say never to hand feed turkeys.",
        "body": """
<p><strong>Short answer:</strong> make your yard look like turkey habitat, with oak trees, open ground to scratch in, native plants, and water, then be patient. Do not hand feed them. Fed turkeys turn bold, and bold turkeys become a problem for everyone on the street.</p>
<p>Wild turkeys live year-round in open forest with clearings mixed in[1]. A yard at the edge of woods, with lawn running into trees, is already close to that recipe. Here is how to attract wild turkeys to your property by nudging it closer.</p>
<h2>How to attract wild turkeys to your property with food</h2>
<p>Turkeys forage in flocks, mostly on the ground, scratching through leaf litter for plant matter[1]. In fall and winter that means acorns first, plus beechnuts, hickory nuts, seeds, and berries. In spring and summer they add greens, grass seed, and insects.</p>
<p>The single best long-term move is planting or keeping oak trees. A mature oak drops a fall buffet no feeder can match, and it feeds jays, deer, and squirrels too. Native fruiting shrubs like serviceberry, winterberry, and dogwood add soft food in other seasons. Leave some leaf litter under the trees instead of raking it bare. That litter is where the scratching happens.</p>
<h2>Why should you not just put out corn or seed?</h2>
<p>Because it works too well, in the wrong way. MassWildlife urges people to never feed wild turkeys, because fed birds lose their fear of people and can turn bold or aggressive, especially in spring[2]. Concentrating birds at one food pile also spreads disease and draws predators to your yard. Some states and cities also prohibit feeding wildlife outright, so check your local rules before putting anything out.</p>
<p>Spilled seed under songbird feeders counts as feeding, by the way. If turkeys start camping under your feeder, clean up the spill, switch to seed that leaves less waste, or pause feeding for a while[2]. Native plants and a water feature attract songbirds without the turkey traffic jam[2].</p>
<h2>What else makes a yard turkey friendly?</h2>
<ul>
<li><strong>Open ground next to cover.</strong> Turkeys like to feed where they can see around them, with woods close by for a quick exit. A lawn edge, a meadow corner, or a mowed path along the tree line all work.</li>
<li><strong>Water.</strong> A shallow birdbath, a small pond, or even a low dish refreshed daily. Turkeys drink and also eat insects around wet edges.</li>
<li><strong>Big trees for the night.</strong> At sundown turkeys fly up into trees to roost[1]. A few tall, sturdy hardwoods or pines near your yard can become a regular bedroom. More on that in <a href="/blog/where-do-wild-turkeys-sleep">where wild turkeys sleep at night</a>, and yes, <a href="/blog/can-wild-turkeys-fly">wild turkeys can fly</a> up there just fine.</li>
<li><strong>Quiet mornings.</strong> Turkeys feed most actively early and late in the day. A yard that is calm at dawn, with dogs inside for the first hour, gets more visits.</li>
<li><strong>Brushy corners.</strong> A brush pile or unmowed thicket gives hens a hidden place to nest on the ground in spring[1].</li>
</ul>
<h2>How long does it take?</h2>
<p>It depends on whether a flock already ranges near you. Turkeys roam widely between roost trees and feeding spots, so a yard on an existing route, like the suburban flocks around <a href="/cambridge-ma">Cambridge, MA</a> or <a href="/rochester-ny">Rochester, NY</a>, may get visits within weeks of a good acorn drop. A yard far from woods may wait years, and that is fine. Plant the oak anyway. Your future self, and the jays, will thank you.</p>
<p>Want to know if turkeys are already near you? Check recent sightings for towns like <a href="/charlotte-nc">Charlotte, NC</a> and <a href="/columbia-sc">Columbia, SC</a>, join a local group from our list of <a href="/blog/turkey-watching-clubs">turkey watching clubs</a>, and <a href="/">sign up for a free Turkey Alert</a> so the next flock near your town lands in your inbox. When they do visit, report them on eBird so the next neighbor gets the same thrill.</p>
""",
        "sources": [
            ("Cornell Lab of Ornithology, All About Birds: Wild Turkey Life History",
             "https://www.allaboutbirds.org/guide/wild_turkey/lifehistory"),
            ("MassWildlife: Prevent conflicts with turkeys",
             "https://www.mass.gov/info-details/prevent-conflicts-with-turkeys"),
        ],
        "faq": [
            ("What food attracts wild turkeys to a yard?",
             "Natural food: acorns from oak trees, other nuts, berries, seeds, greens, and insects. Planting oaks and native fruiting shrubs works better, and safer, than putting out corn or seed."),
            ("Is it illegal to feed wild turkeys?",
             "It depends on where you live. Some states and cities prohibit feeding wildlife, and wildlife agencies advise against feeding turkeys everywhere because fed birds become bold and sometimes aggressive. Check your local rules."),
            ("Will turkeys come to a small suburban yard?",
             "Yes, if a flock ranges nearby. Turkeys are common in suburbs with lawns, oak trees, and woods nearby. Open ground next to tree cover is the key combination."),
            ("How do I stop turkeys from camping under my bird feeder?",
             "Clean up spilled seed, use feeders that keep seed off the ground, or pause feeding for a while. MassWildlife recommends native plants and water instead of feeders where turkeys are a problem."),
        ],
    },
    {
        "slug": "where-do-wild-turkeys-sleep",
        "title": "Where do wild turkeys sleep at night?",
        "summary": "Up a tree. Wild turkeys fly into high branches at sundown and sleep there, which surprises almost everyone the first time they see it.",
        "description": "Wild turkeys sleep in trees at night, flying up to high branches at sundown to roost safely away from ground predators. Here is how roosting works and how to watch it.",
        "body": """
<p><strong>Short answer:</strong> wild turkeys sleep in trees. At sundown a flock flies up into the lower limbs, then works its way branch by branch to a high roost spot for the night[1].</p>
<p>It sounds wrong the first time you hear it. These are big, heavy birds that spend all day walking. Then dusk comes, wings start thumping, and a dozen turkeys are sitting in an oak like oversized ornaments.</p>
<h2>Why do turkeys sleep in trees?</h2>
<p>Safety. Turkeys see poorly in the dark, and the ground at night belongs to coyotes, bobcats, and raccoons. A high branch puts a sleeping flock out of easy reach. They usually roost together as a flock, though sometimes a bird sleeps alone[1].</p>
<h2>What kind of tree do turkeys roost in?</h2>
<p>Big, mature trees with sturdy, fairly horizontal branches. Oaks and pines are classic choices, and dense evergreens offer shelter on cold, windy nights. Flocks often return to the same general roosting area, the wooded ridge or creek bottom they trust, without necessarily using the exact same tree every night.</p>
<p>That is why towns with mature tree canopy, from <a href="/madison-wi">Madison, WI</a> to <a href="/pittsburgh-pa">Pittsburgh, PA</a>, can have turkeys commuting over rooftops at dusk. If your yard has tall trees, our guide to <a href="/blog/how-to-get-turkeys-to-your-backyard">how to attract wild turkeys to your property</a> covers the rest of the setup.</p>
<h2>When do turkeys fly up to roost?</h2>
<p>Around sundown. The flock drifts toward the roost trees in late afternoon, feeds a bit underneath, then flies up one bird at a time with loud, labored wingbeats[1]. In the morning they glide down, call to regroup, and start feeding. Early morning and late afternoon are also when turkeys are most active on the ground, which is why sightings cluster at those hours.</p>
<h2>Are there exceptions?</h2>
<p>Yes, mothers. Hens nest on the ground in dead leaves at the base of trees or under brush[1], and newly hatched poults cannot fly, so they sleep on the ground under their mother for the first couple of weeks until their wings can carry them up[2]. After that, it is trees for everyone.</p>
<h2>How can you watch turkeys roost?</h2>
<p>Pick a spot near big trees at the edge of a field or park, arrive before sunset, and stay still and quiet. Listen for wingbeats and soft clucks as birds settle. Curious how they get up there? <a href="/blog/can-wild-turkeys-fly">Can wild turkeys fly</a> has the speed, height, and distance. A local group from our list of <a href="/blog/turkey-watching-clubs">turkey watching clubs</a> can point you to a known roost near <a href="/louisville-ky">Louisville, KY</a> or wherever you live. And <a href="/">get a free Turkey Alert</a> so you know when a flock has been reported near your town before you head out.</p>
""",
        "sources": [
            ("Cornell Lab of Ornithology, All About Birds: Wild Turkey Life History",
             "https://www.allaboutbirds.org/guide/wild_turkey/lifehistory"),
            ("National Audubon Society: Our Favorite Fascinating Bird Behaviors",
             "https://www.audubon.org/magazine/our-favorite-fascinating-bird-behaviors-2020-audubon-photo-awards"),
        ],
        "faq": [
            ("Do wild turkeys really sleep in trees?",
             "Yes. At sundown they fly into lower limbs and move up to a high roost spot, usually as a flock. It keeps them safer from ground predators while they sleep."),
            ("What time do turkeys go to roost?",
             "Around sundown. The flock gathers near the roost trees in late afternoon and flies up as light fades, then glides down in the morning to feed."),
            ("Do turkeys roost in the same tree every night?",
             "They often return to the same general roosting area, like a wooded ridge or creek bottom, but not always the exact same tree."),
            ("Where do baby turkeys sleep?",
             "On the ground under their mother for the first couple of weeks, until their wings are strong enough to fly up into the roost trees with her."),
        ],
    },
]


def _blog_shell(title, description, canonical, body_html, jsonld=""):
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<meta name="description" content="{description}">
<meta name="robots" content="index, follow">
<link rel="canonical" href="{canonical}">
<meta name="theme-color" content="#8a5a2b">
<script async src="https://scripts.simpleanalyticscdn.com/latest.js"></script>
{ANALYTICS_JS}
<meta property="og:type" content="article">
<meta property="og:site_name" content="Turkey Alert">
<meta property="og:title" content="{title}">
<meta property="og:description" content="{description}">
<meta property="og:url" content="{canonical}">
<meta name="twitter:card" content="summary">
<meta name="twitter:title" content="{title}">
<meta name="twitter:description" content="{description}">
{jsonld}
<link rel="icon" href="data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 100 100%22><text y=%22.9em%22 font-size=%2290%22>🦃</text></svg>">
<link rel="icon" type="image/png" sizes="64x64" href="/favicon.png">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<link href="https://api.fontshare.com/v2/css?f[]=switzer@400,700&display=swap" rel="stylesheet">
<link href="https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;600;700&display=swap" rel="stylesheet">
<style>
body {{ font-family: 'DM Sans', system-ui, sans-serif; font-size: 18px; line-height: 28px; color: #282220; background: #faf6ef; margin: 0; padding: 48px 16px; }}
.card {{ max-width: 560px; margin: 0 auto; background: #fffdf8; border: 1px solid #e8ddd0; border-radius: 20px; padding: 32px 28px; box-shadow: 0 8px 30px rgba(40, 34, 32, 0.08); }}
h1 {{ font-family: 'Switzer', Arial, sans-serif; font-size: 34px; line-height: 1.1; letter-spacing: -0.5px; margin: 12px 0 8px; }}
h1 .turkey {{ font-size: 44px; display: block; margin-bottom: 4px; }}
h2 {{ font-family: 'Switzer', Arial, sans-serif; font-size: 22px; line-height: 1.2; margin: 28px 0 4px; }}
p {{ margin: 0 0 12px; }}
ul {{ margin: 4px 0 12px; padding-left: 20px; }}
li {{ margin: 6px 0; }}
a {{ color: #8a5a2b; font-weight: 700; }}
.date {{ color: #6b6560; font-size: 14px; }}
sup {{ font-size: 11px; color: #8a5a2b; }}
.sources {{ margin: 24px 0 4px; border-top: 1px solid #e8ddd0; padding-top: 8px; }}
.sources p {{ font-size: 13px; font-weight: 700; margin: 0 0 2px; }}
.sources ol {{ margin: 0; padding-left: 18px; }}
.sources li {{ font-size: 13px; line-height: 1.5; color: #6b6560; margin: 2px 0; }}
.faq {{ margin-top: 32px; border-top: 1px solid #e8ddd0; padding-top: 8px; }}
.faq details {{ border-bottom: 1px solid #e8ddd0; padding: 12px 0; }}
.faq summary {{ display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; cursor: pointer; font-weight: 700; font-size: 16px; list-style: none; }}
.faq summary::-webkit-details-marker {{ display: none; }}
.faq summary::after {{ content: "+"; flex-shrink: 0; color: #8a5a2b; }}
.faq details[open] summary::after {{ content: "\\2212"; color: #8a5a2b; }}
.faq details p {{ color: #6b6560; font-size: 15px; line-height: 1.5; margin: 8px 0 4px; }}
.post {{ border-bottom: 1px solid #e8ddd0; padding: 16px 0; }}
.post h2 {{ margin: 0 0 4px; font-size: 20px; }}
.post p {{ margin: 0 0 4px; }}
.madeby {{ color: #6b6560; font-size: 13px; line-height: 1.6; text-align: center; margin: 24px 0 0; }}
.madeby a {{ color: #8a5a2b; }}
</style></head>
<body>
<div class="card">
{body_html}
<p class="madeby"><a href="/">Home</a> &middot; <a href="/towns">Towns</a> &middot; <a href="/blog">Blog</a> &middot; <a href="/whats-new">What&rsquo;s new</a> &middot; <a href="/about">About</a></p>
</div>
{EXIT_MODAL_HTML}</body></html>
"""


def blog_index():
    """Blog index, same look as the towns index."""
    posts = ""
    for post in BLOG_POSTS:
        posts += f"""<div class="post">
<h2><a href="/blog/{post['slug']}">{post['title']}</a></h2>
<p class="date">{post.get('date', 'December 16, 2026')}</p>
<p>{post['summary']}</p>
</div>
"""
    body = f"""<h1><span class="turkey">🦃</span>Turkey Alert Blog</h1>
<p>Notes on watching wild turkeys, from clubs to join to where they sleep at night.</p>
{posts}"""
    return _blog_shell(
        "Blog | Turkey Alert",
        "The Turkey Alert blog: turkey watching clubs to join, how to attract wild turkeys to your property, and where wild turkeys sleep at night.",
        "https://turkeyalert.com/blog", body)


def blog_post(slug):
    """One blog article, or None for an unknown slug."""
    import html as _html
    for post in BLOG_POSTS:
        if post["slug"] != slug:
            continue
        body_html = re.sub(r"\[(\d+)\]", r"<sup>\1</sup>", post["body"])
        sources = "".join(
            f'<li><a href="{_html.escape(url)}" target="_blank" rel="noopener">'
            f"{_html.escape(label)}</a></li>"
            for label, url in post["sources"]
        )
        faq_html = "".join(_render_faq_item(item) for item in post["faq"])
        canonical = f"https://turkeyalert.com/blog/{slug}"
        article_json = json.dumps({
            "@context": "https://schema.org",
            "@type": "Article",
            "headline": post["title"],
            "description": post["description"],
            "datePublished": post.get("date_iso", "2026-12-16"),
            "author": {"@type": "Person", "name": "Dan Staub",
                       "url": "https://www.danstaub.com"},
            "publisher": {"@type": "Organization", "name": "Turkey Alert",
                          "url": "https://turkeyalert.com/"},
            "mainEntityOfPage": canonical,
        })
        faq_json = json.dumps({
            "@context": "https://schema.org",
            "@type": "FAQPage",
            "mainEntity": [
                {"@type": "Question", "name": q,
                 "acceptedAnswer": {"@type": "Answer", "text": a}}
                for q, a in post["faq"]
            ],
        })
        jsonld = (f'<script type="application/ld+json">\n{article_json}\n</script>\n'
                  f'<script type="application/ld+json">\n{faq_json}\n</script>')
        body = f"""<h1><span class="turkey">🦃</span>{post['title']}</h1>
<p class="date">{post.get('date', 'December 16, 2026')}</p>
{body_html}
<div class="sources"><p>Sources</p><ol>{sources}</ol></div>
<div class="faq">
<h2>Questions</h2>
{faq_html}</div>"""
        return _blog_shell(f"{post['title']} | Turkey Alert",
                           post["description"], canonical, body, jsonld)
    return None



def preference_page(email="", token="", frequency=None, message=""):
    import html
    safe = lambda value: html.escape(str(value), quote=True)
    fields = ""
    if frequency in FREQUENCIES:
        fields = f"""
        <form method="post" action="/preferences">
          <input type="hidden" name="email" value="{safe(email)}">
          <input type="hidden" name="token" value="{safe(token)}">
          <label class="choice"><input type="radio" name="frequency" value="instant" {"checked" if frequency == "instant" else ""}>
            <span><strong>Every sighting</strong><small>An email whenever a new turkey sighting is reported.</small></span>
          </label>
          <label class="choice"><input type="radio" name="frequency" value="daily" {"checked" if frequency == "daily" else ""}>
            <span><strong>Daily recap</strong><small>One email at 5 PM local time with sightings from the last 24 hours across your towns. No email when there are none.</small></span>
          </label>
          <button type="submit">Save preference</button>
        </form>
        <p class="note">Applies to all your subscribed towns. If you follow several towns, delivery follows the first town’s local time.</p>
        """
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <meta name="robots" content="noindex,nofollow"><meta name="referrer" content="no-referrer">
    <title>Email preferences | Turkey Alert</title>
    <style>
    body{{margin:0;background:#faf6ef;color:#282220;font:16px/1.5 system-ui,sans-serif;padding:48px 18px}}
    main{{max-width:480px;margin:auto;background:#fffdf8;padding:28px;border:1px solid #e8ddd0;border-radius:20px}}
    .brand{{color:#8a5a2b;font-size:14px;font-weight:750;letter-spacing:.06em}}
    h1{{font-size:30px;line-height:1.15;margin:14px 0}} p{{margin:10px 0}}
    .choice{{display:flex;gap:12px;align-items:flex-start;border:1px solid #e8ddd0;border-radius:12px;padding:16px;margin:12px 0;cursor:pointer}}
    .choice:has(input:checked){{border-color:#8a5a2b;background:#faf6ef}}
    input[type=radio]{{accent-color:#8a5a2b;margin:5px 0 0}} small{{display:block;color:#6b6560;margin-top:4px}}
    button{{border:0;background:#8a5a2b;color:white;border-radius:999px;width:100%;padding:14px;font:700 16px system-ui;cursor:pointer}}
    .note{{font-size:13px;color:#6b6560}} a{{color:#8a5a2b}} .status{{color:#315d3c;font-weight:650}}
    </style></head><body><main>
      <div class="brand">🦃 TURKEY ALERT</div><h1>Email preferences</h1>
      {f'<p class="status" role="status">{safe(message)}</p>' if message else ''}
      {f'<p>Choose how often we email {safe(email)}.</p>' if fields else ''}
      {fields}<p class="note"><a href="/">Back to Turkey Alert</a></p>
    </main></body></html>"""


def change_frequency(email, token, frequency=None):
    load_dotenv()
    if not EMAIL_RE.fullmatch(email) or not valid_token(email, token):
        return preference_page(message="This preference link is invalid. Please use the link in your latest alert."), 403
    with DATA_LOCK:
        subs = load_subscribers()
        current = frequency_for(subs, email)
        if current is None:
            return preference_page(message="No active subscription found."), 404
        if frequency is not None:
            if frequency not in FREQUENCIES:
                return preference_page(email, token, current, "Choose a valid frequency."), 400
            if current != frequency:
                if frequency == "instant":
                    clear_recap(recap_path(os.environ.get("STATE_FILE", os.path.join(BASE, "seen.json"))), email)
                for sub in subs:
                    if sub.get("email", "").lower() == email:
                        from datetime import datetime, timezone
                        sub["frequency"] = frequency
                        sub["frequency_changed_at"] = datetime.now(timezone.utc).isoformat()
                save_subscribers(subs)
            msg = ("Saved! You’ll receive a daily recap at 5 PM local time when there are new sightings."
                   if frequency == "daily" else "Saved! You’ll receive an alert for every new sighting.")
            return preference_page(email, token, frequency, msg), 200
    return preference_page(email, token, current), 200


class Handler(BaseHTTPRequestHandler):
    def _send(self, html, status=200):
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(html.encode())

    def _send_preference(self, body, status):
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/preferences":
            fields = urllib.parse.parse_qs(parsed.query)
            email = fields.get("email", [""])[0].strip().lower()
            token = fields.get("token", [""])[0]
            return self._send_preference(*change_frequency(email, token))
        if parsed.path.startswith("/alert-maps/"):
            png = read_hosted_map(parsed.path[len("/alert-maps/"):])
            if png is None:
                return self._send("Not found", 404)
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(png)))
            self.send_header("Cache-Control", "public, max-age=31536000, immutable")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(png)
            return
        if parsed.path == "/robots.txt":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"User-agent: *\nAllow: /\nSitemap: https://turkeyalert.com/sitemap.xml\n")
            return
        if parsed.path in ("/favicon.png", "/favicon.ico"):
            if not FAVICON_PNG:
                return self._send("Not found", 404)
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(FAVICON_PNG)
            return
        if parsed.path == "/apple-touch-icon.png":
            if not APPLE_TOUCH_ICON_PNG:
                return self._send("Not found", 404)
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(APPLE_TOUCH_ICON_PNG)
            return
        if parsed.path == "/sitemap.xml":
            self.send_response(200)
            self.send_header("Content-Type", "application/xml; charset=utf-8")
            self.end_headers()
            self.wfile.write(b'<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n<url><loc>https://turkeyalert.com/</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/towns</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/whats-new</loc><changefreq>monthly</changefreq></url>\n<url><loc>https://turkeyalert.com/about</loc><changefreq>monthly</changefreq></url>\n<url><loc>https://turkeyalert.com/blog</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/blog/why-do-wild-turkeys-gobble</loc><changefreq>monthly</changefreq></url>\n<url><loc>https://turkeyalert.com/blog/can-wild-turkeys-fly</loc><changefreq>monthly</changefreq></url>\n<url><loc>https://turkeyalert.com/blog/turkey-watching-clubs</loc><changefreq>monthly</changefreq></url>\n<url><loc>https://turkeyalert.com/blog/how-to-get-turkeys-to-your-backyard</loc><changefreq>monthly</changefreq></url>\n<url><loc>https://turkeyalert.com/blog/where-do-wild-turkeys-sleep</loc><changefreq>monthly</changefreq></url>\n<url><loc>https://turkeyalert.com/cambridge-ma</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/staten-island-ny</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/rochester-ny</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/winthrop-harbor-il</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/evanston-il</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/beverly-il</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/south-holland-il</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/bull-valley-il</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/pittsburgh-pa</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/minneapolis-mn</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/toms-river-nj</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/ava-mo</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/springfield-mo</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/custer-sd</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/kerrville-tx</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/ocala-fl</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/kane-pa</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/emporia-ks</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/talladega-al</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/black-river-falls-wi</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/charlotte-nc</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/louisville-ky</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/fort-collins-co</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/madison-wi</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/columbia-sc</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/roswell-ga</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/ann-arbor-mi</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/salt-lake-city-ut</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/portland-me</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/columbus-oh</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/eugene-or</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/knoxville-tn</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/burlington-vt</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/bloomington-in</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/boise-id</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/charlottesville-va</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/arvada-co</loc><changefreq>weekly</changefreq></url>\n</urlset>\n')
            return
        if parsed.path == "/admin":
            import hmac
            key = urllib.parse.parse_qs(parsed.query).get("key", [""])[0]
            if not ADMIN_KEY:
                return self._send(page("<p><strong>Admin is not set up yet.</strong> Set ADMIN_KEY in Railway Variables, then open /admin?key=... with that key.</p>"), 404)
            if not hmac.compare_digest(key, ADMIN_KEY):
                return self._send(page("<p><strong>Wrong key.</strong></p>"), 403)
            return self._send(admin_page(load_subscribers()))
        if parsed.path == "/unsubscribe":
            email = urllib.parse.parse_qs(parsed.query).get("email", [""])[0].lower().strip()
            with DATA_LOCK:
                subs = load_subscribers()
                kept = [s for s in subs if s.get("email", "").lower() != email]
                if len(kept) != len(subs):
                    save_subscribers(kept)
                    clear_recap(recap_path(os.environ.get("STATE_FILE", os.path.join(BASE, "seen.json"))), email, unsubscribe=True)
            if len(kept) != len(subs):
                sync_resend_contact(email, unsubscribed=True)
                msg = f"<p><strong>{email}</strong> is unsubscribed. No more turkey alerts.</p>"
            else:
                msg = "<p>That email was not on the list.</p>"
            return self._send(page(msg))
        if parsed.path == "/towns":
            return self._send(towns_index())
        if parsed.path == "/whats-new":
            return self._send(whats_new())
        if parsed.path == "/about":
            return self._send(about())
        if parsed.path == "/blog":
            return self._send(blog_index())
        if parsed.path.startswith("/blog/"):
            post = blog_post(parsed.path[len("/blog/"):].strip("/"))
            if post is None:
                return self._send("Not found", 404)
            return self._send(post)
        if parsed.path.strip("/") in NEW_TOWN_PAGES:
            return self._send(town_page_new(parsed.path.strip("/")))
        if parsed.path == "/cambridge-ma":
            return self._send(town_page_cambridge())
        if parsed.path == "/staten-island-ny":
            return self._send(town_page_staten_island())
        if parsed.path == "/rochester-ny":
            return self._send(town_page_rochester())
        if parsed.path == "/winthrop-harbor-il":
            return self._send(town_page_winthrop_harbor())
        if parsed.path == "/evanston-il":
            return self._send(town_page_evanston())
        if parsed.path == "/beverly-il":
            return self._send(town_page_beverly())
        if parsed.path == "/south-holland-il":
            return self._send(town_page_south_holland())
        if parsed.path == "/bull-valley-il":
            return self._send(town_page_bull_valley())
        if parsed.path == "/pittsburgh-pa":
            return self._send(town_page_pittsburgh())
        if parsed.path == "/minneapolis-mn":
            return self._send(town_page_minneapolis())
        if parsed.path == "/toms-river-nj":
            return self._send(town_page_toms_river())
        if parsed.path == "/ava-mo":
            return self._send(town_page_ava())
        if parsed.path == "/springfield-mo":
            return self._send(town_page_springfield())
        if parsed.path == "/custer-sd":
            return self._send(town_page_custer())
        if parsed.path == "/kerrville-tx":
            return self._send(town_page_kerrville())
        if parsed.path == "/ocala-fl":
            return self._send(town_page_ocala())
        if parsed.path == "/kane-pa":
            return self._send(town_page_kane())
        if parsed.path == "/emporia-ks":
            return self._send(town_page_emporia())
        if parsed.path == "/talladega-al":
            return self._send(town_page_talladega())
        if parsed.path == "/black-river-falls-wi":
            return self._send(town_page_black_river_falls())
        if parsed.path == "/charlotte-nc":
            return self._send(town_page_charlotte())
        if parsed.path == "/louisville-ky":
            return self._send(town_page_louisville())
        if parsed.path == "/fort-collins-co":
            return self._send(town_page_fort_collins())
        if parsed.path == "/madison-wi":
            return self._send(town_page_madison())
        if parsed.path == "/columbia-sc":
            return self._send(town_page_columbia())
        if parsed.path == "/roswell-ga":
            return self._send(town_page_roswell())
        if parsed.path.startswith("/towns/"):
            # Old town URLs redirect to the short form, so links and
            # search results pointing at /towns/<slug> keep working.
            slug = parsed.path[len("/towns/"):]
            if slug in TOWN_PAGES:
                self.send_response(301)
                self.send_header("Location", f"/{slug}")
                self.end_headers()
                return
            return self._send("Not found", 404)
        if parsed.path not in ("/", ""):
            # Unknown paths must 404, not serve the homepage. Old URLs
            # from before Turkey Alert owned this domain (recipe pages)
            # were returning 200 with homepage content, so Google kept
            # indexing them for cooking searches.
            return self._send(page("<p><strong>Oops, this is probably not what "
                                   "you were looking for.</strong> That page does "
                                   "not exist anymore. Head to our "
                                   "<a href=\"/\">homepage</a> instead to get "
                                   "free alerts when wild turkeys are spotted "
                                   "near your town.</p>"), 404)
        # Prefill the email box when the link came from an alert email,
        # so adding another town is just pick a town and submit.
        prefill = urllib.parse.parse_qs(parsed.query).get("email", [""])[0].strip()
        if not EMAIL_RE.match(prefill):
            prefill = ""
        return self._send(page(email=prefill, extra_section=homepage_sightings_html(),
                               popup_html=sighting_popup_html()))

    def do_POST(self):
        if urllib.parse.urlparse(self.path).path == "/preferences":
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 4096:
                return self._send_preference(preference_page(message="Invalid preference request."), 400)
            fields = urllib.parse.parse_qs(self.rfile.read(length).decode())
            email = fields.get("email", [""])[0].strip().lower()
            token = fields.get("token", [""])[0]
            frequency = fields.get("frequency", [""])[0]
            return self._send_preference(*change_frequency(email, token, frequency))
        if urllib.parse.urlparse(self.path).path == "/event":
            try:
                length = min(int(self.headers.get("Content-Length") or 0), 4096)
                payload = json.loads(self.rfile.read(length) or b"{}")
                record_event(str(payload.get("event", "")), payload.get("metadata") or {},
                             str(payload.get("referrer", ""))[:500])
            except Exception:
                pass
            self.send_response(204)
            self.end_headers()
            return
        if urllib.parse.urlparse(self.path).path != "/subscribe":
            return self._send("Not found", 404)
        length = int(self.headers.get("Content-Length", 0))
        fields = urllib.parse.parse_qs(self.rfile.read(length).decode())
        email = fields.get("email", [""])[0].lower().strip()
        requested_frequency = fields.get("frequency", ["instant"])[0]
        if requested_frequency not in FREQUENCIES:
            requested_frequency = "instant"
        # One free-form box takes a town or a ZIP code. A 5-digit value
        # goes down the ZIP path, anything else the town path. An empty
        # box is an error, never a silent default town (was Roswell).
        place = fields.get("place", [""])[0].strip()
        if ZIP_RE.match(place):
            zip_code, custom = place, ""
        else:
            zip_code, custom = "", place
        if not EMAIL_RE.match(email):
            return self._send(page("<p><strong>That does not look like an email address.</strong></p>", place=place), 400)
        if not place:
            return self._send(
                page("<p><strong>Enter a town or ZIP code.</strong> Try a town and state, like Asheville, NC, or a ZIP code, like 30075.</p>", email=email),
                400,
            )

        # A ZIP code resolves to the same "Town, ST" the town path
        # produces, so alerts read the same either way.
        zip_used = ""
        if zip_code:
            import html
            m = ZIP_RE.match(zip_code)
            if not m:
                return self._send(
                    page(f"<p><strong>'{html.escape(zip_code)}' does not look like a ZIP code.</strong> Enter 5 digits, like 30075.</p>", email=email, place=place),
                    400,
                )
            found = geocode_zip(m.group(1))
            if not found:
                return self._send(
                    page(f"<p><strong>Could not find ZIP code '{m.group(1)}'.</strong> Check the digits and try again.</p>", email=email, place=place),
                    400,
                )
            town_name, lat, lng = found
            zip_used = m.group(1)
        else:
            found = geocode_town(custom)
            if not found:
                return self._send(
                    page(f"<p><strong>Could not find '{custom}'.</strong> Try a town and state, like Asheville, NC.</p>", email=email, place=place),
                    400,
                )
            town_name, lat, lng = found
            # Shorten Nominatim's long display name to "Town, State" when possible.
            # The county sits between town and state ("Madison, Morgan County,
            # Georgia, ..."), so skip a county part.
            parts = [p.strip() for p in town_name.split(",")]
            state_parts = [p for p in parts[1:] if not p.endswith("County")]
            town_name = f"{parts[0]}, {state_parts[0]}" if state_parts else parts[0]

        # Radius lookups may use external APIs; don't hold the data lock
        # during them. Recheck membership within the lock before saving.
        subs = load_subscribers()
        existing = [s for s in subs if s.get("email", "").lower() == email]
        def matches_town(sub):
            return (round(float(sub.get("lat") or 0), 4) == round(lat, 4)
                    and round(float(sub.get("lng") or 0), 4) == round(lng, 4))
        dist_km = 40 if any(matches_town(s) for s in existing) else choose_radius(lat, lng)
        with DATA_LOCK:
            subs = load_subscribers()
            existing = [s for s in subs if s.get("email", "").lower() == email]
            same_town = [s for s in existing if matches_town(s)]
            # Public signups can choose a frequency for a NEW email, but
            # cannot silently change someone else's existing subscription.
            frequency = frequency_for(existing, email) or requested_frequency
            if not same_town:
                from datetime import datetime, timezone
                record = {
                    "email": email, "town": town_name, "lat": lat, "lng": lng, "dist_km": dist_km,
                    "frequency": frequency, "subscribed_at": datetime.now(timezone.utc).isoformat(),
                    "frequency_changed_at": (existing[0].get("frequency_changed_at") if existing else datetime.now(timezone.utc).isoformat())
                }
                if zip_used:
                    record["zip"] = zip_used
                subs.append(record)
                save_subscribers(subs)
        frequency_label = "daily recaps" if frequency == "daily" else "an alert for every new sighting"
        import html
        safe_town, safe_email = html.escape(town_name), html.escape(email)
        if same_town:
            msg = (f"<p><strong>You're already in for {safe_town}, {safe_email}.</strong> "
                   f"You currently receive {frequency_label}. Use the preference link in any new alert to change this.</p>")
        else:
            sync_resend_contact(email)
            welcome_sent = send_welcome_email(email, town_name, dist_km, frequency)
            if existing:
                town_list = ", ".join(html.escape(x.get("town") or "") for x in existing + [record])
                msg = (f"<p><strong>Added {safe_town}, {safe_email}.</strong> You will now receive {frequency_label} for {town_list}. "
                       f"Use the preference link in your emails to make changes.</p>")
            else:
                msg = (f"<p><strong>You're in, {safe_email}.</strong> You will receive {frequency_label} near {safe_town}. "
                       + ("A welcome email is on its way. " if welcome_sent else "")
                       + "Want another town too? Sign up again with the same email.</p>")
        # Seed this town now, so the next poll does not email sightings
        # from days ago. Best effort, never blocks the signup response.
        seed_town(lat, lng, same_town[0].get("dist_km", 40) if same_town else dist_km)
        # Keep their email filled in on the confirmation page, so adding
        # another town is just pick a town and submit.
        state = town_name.rsplit(", ", 1)[-1] if ", " in town_name else ""
        event_name = "signup_already_in" if same_town else "signup_completed"
        return self._send(page(msg, email=email, place="", analytics_event=(event_name, {"town": town_name, "state": state})))

    def log_message(self, *args):
        pass


def poll_loop():
    """Run the eBird poller in-process every 30 minutes.

    This runs in the same container as the signup page, so it shares
    subscribers.json and seen.json with it. A separate Railway cron
    service would not see those files: Railway gives each service its
    own ephemeral filesystem, and volumes cannot be shared between
    services, so a separate cron would find zero subscribers every run
    and re-email the same sightings.
    """
    try:
        import turkey_alert
    except ImportError as e:
        print(f"Poller disabled: cannot import turkey_alert: {e}", file=sys.stderr)
        return
    interval = int(os.environ.get("POLL_INTERVAL_SECONDS", "1800"))
    state_file = os.environ.get("STATE_FILE", os.path.join(BASE, "seen.json"))
    first = not os.path.exists(state_file)
    while True:
        argv = ["turkey_alert.py", "--seed"] if first else ["turkey_alert.py"]
        first = False
        saved_argv = sys.argv
        sys.argv = argv
        try:
            turkey_alert.main()
        except SystemExit as e:
            # Missing keys, eBird 403, etc: log and retry next interval,
            # do not kill the web server.
            print(f"Poller run exited ({e.code}), will retry in {interval}s.", file=sys.stderr)
        except Exception as e:
            print(f"Poller run failed: {e}, will retry in {interval}s.", file=sys.stderr)
        finally:
            sys.argv = saved_argv
        time.sleep(interval)


# Operator-requested daily recap switches. Dan names the subscribers; the
# list lives in code so no dashboard step is needed. Each applies once
# (marker file), so a later choice by the subscriber is honored.
OPERATOR_DAILY_RECAP_EMAILS = {"chloeesps@proton.me"}


def apply_recap_opt_in():
    """Apply explicit operator requests once, never undo a later user choice."""
    import hashlib
    from datetime import datetime, timezone
    emails = {e.strip().lower() for e in OPERATOR_DAILY_RECAP_EMAILS if e.strip()}
    env_email = os.environ.get("DAILY_RECAP_OPT_IN_EMAIL", "").strip().lower()
    if EMAIL_RE.fullmatch(env_email):
        emails.add(env_email)
    for email in sorted(emails):
        if not EMAIL_RE.fullmatch(email):
            continue
        _apply_recap_opt_in(email, hashlib, datetime, timezone)


def _apply_recap_opt_in(email, hashlib, datetime, timezone):
    fingerprint = hashlib.sha256(email.encode()).hexdigest()[:16]
    marker = os.path.join(os.path.dirname(os.path.abspath(SUBSCRIBERS_FILE)), f".recap_opt_in_{fingerprint}.json")
    if os.path.exists(marker):
        return
    with DATA_LOCK:
        subs = load_subscribers()
        matches = [row for row in subs if row.get("email", "").lower() == email]
        if not matches:
            print(f"RECAP_OPT_IN missing subscriber fingerprint={fingerprint}", file=sys.stderr, flush=True)
            return
        if frequency_for(matches, email) != "daily":
            now = datetime.now(timezone.utc).isoformat()
            for row in matches:
                row["frequency"] = "daily"
                row["frequency_changed_at"] = now
            save_subscribers(subs)
        atomic_json(marker, {"completed": True, "towns": len(matches)})
        verified = frequency_for(load_subscribers(), email) == "daily"
        from daily_recaps import subscriber_zone
        try:
            zone = subscriber_zone(matches).key
        except Exception as exc:
            zone = "unknown"
            print(f"RECAP_OPT_IN timezone lookup failed: {type(exc).__name__}", file=sys.stderr, flush=True)
        print(f"RECAP_OPT_IN verified={verified} fingerprint={fingerprint} towns={len(matches)} local_timezone={zone}", flush=True)


if __name__ == "__main__":
    print(f"Turkey alert signup running on http://localhost:{PORT}")
    apply_recap_opt_in()
    from contact_backfill import run_once
    threading.Thread(target=run_once, args=(load_subscribers, SUBSCRIBERS_FILE), daemon=True).start()
    if os.environ.get("DISABLE_POLLER", "") != "1":
        from turkey_alert import daily_recap_loop
        threading.Thread(target=daily_recap_loop, daemon=True).start()
        threading.Thread(target=poll_loop, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
