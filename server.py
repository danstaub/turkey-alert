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

BASE = os.path.dirname(os.path.abspath(__file__))
SUBSCRIBERS_FILE = os.environ.get("SUBSCRIBERS_FILE", os.path.join(BASE, "subscribers.json"))
PORT = int(os.environ.get("PORT", "8000"))
ADMIN_KEY = os.environ.get("ADMIN_KEY", "")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
ZIP_RE = re.compile(r"^(\d{5})(?:-\d{4})?$")

# Email footer: keep it short and friendly, not the full legal wording.
# The full attribution lives on the signup page below (EBIRD_ATTRIBUTION_HTML).
# This still credits eBird.org as the source, and turns it into a nudge:
# post your own sightings on eBird, that's what makes these alerts happen.
EBIRD_ATTRIBUTION_TEXT = (
    "Seen a turkey yourself? Post it on eBird, that's what makes the next alert happen.\n"
    "Sightings from eBird.org\n"
)
# Full eBird attribution for the signup page, required by the eBird API
# Terms of Use, Section 3: attribute eBird.org as the source wherever
# the data is used or displayed, with a link back to eBird.org where possible.
EBIRD_ATTRIBUTION_HTML = (
    '<p class="attribution">Data from <a href="https://ebird.org">eBird.org</a><br>'
    "Sightings by eBird, Cornell Lab of Ornithology.<br>"
    "Not endorsed by Cornell Lab of Ornithology.</p>"
)

# FAQ schema for search engines, same questions and answers as the
# Questions section on the page. Keep the two in sync.
FAQ_JSONLD = """<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {"@type": "Question", "name": "How can I find wild turkeys near me?", "acceptedAnswer": {"@type": "Answer", "text": "Wild turkeys are reported by birders on eBird. Leave your email on Turkey Alert and it will email you when one is reported within 25 miles of your town."}},
    {"@type": "Question", "name": "How do I get notified when a wild turkey is spotted near me?", "acceptedAnswer": {"@type": "Answer", "text": "Sign up with your email and pick your town or enter your ZIP code. Every 30 minutes Turkey Alert checks eBird for new Wild Turkey sightings near you, and emails you when one shows up."}},
    {"@type": "Question", "name": "When are wild turkeys most active?", "acceptedAnswer": {"@type": "Answer", "text": "Early morning and late afternoon, when they come down from their roost trees to feed in fields and open woods. Midday they are harder to spot."}},
    {"@type": "Question", "name": "Do wild turkeys stay in the same area?", "acceptedAnswer": {"@type": "Answer", "text": "Not really. A flock roams between roost trees and feeding spots, so a sighting is a snapshot of where they were, not where they live."}},
    {"@type": "Question", "name": "Why haven't I gotten a turkey alert yet?", "acceptedAnswer": {"@type": "Answer", "text": "Turkeys are rare, and alerts only come from sightings birders post on eBird within 25 miles of your town. Most weeks there is nothing to report."}},
    {"@type": "Question", "name": "Can I get alerts for more than one town?", "acceptedAnswer": {"@type": "Answer", "text": "Yes. Sign up again with the same email and pick another town. Add as many towns as you want to your account."}},
    {"@type": "Question", "name": "Is Turkey Alert free?", "acceptedAnswer": {"@type": "Answer", "text": "Yes, free."}},
    {"@type": "Question", "name": "How do I stop the alerts?", "acceptedAnswer": {"@type": "Answer", "text": "Every alert email has an unsubscribe link. It takes you off every town at once."}}
  ]
}
</script>"""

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
    "Cambridge, MA": (42.3656347, -71.1040018),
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
    with open(SUBSCRIBERS_FILE, "w") as f:
        json.dump(subs, f, indent=2)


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


def send_welcome_email(email, town_name):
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
    payload = {
        "from": from_email,
        "to": [email],
        "subject": f"You're in, Turkey Alert is on for {town_name}",
        "text": (
            f"You're all set for Turkey Alert.\n\n"
            f"You will get an email whenever a Wild Turkey "
            f"is reported on eBird within 25 miles of {town_name}.\n\n"
            f"Turkeys are rare in most towns, so expect silence most weeks, "
            f"not spam. One email per sighting.\n\n"
            f"{EBIRD_ATTRIBUTION_TEXT}"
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


def seed_town(lat, lng):
    """Seed a new or changed town at signup, so the next poll does not
    email days-old sightings. Best effort only, never blocks signup:
    turkey_alert.seed_location never raises, and the poller's per-group
    seed is the backstop if this fails."""
    try:
        import turkey_alert
    except ImportError as e:
        print(f"Town seed skipped: cannot import turkey_alert: {e}", file=sys.stderr)
        return
    try:
        turkey_alert.seed_location(lat, lng, 40)
    except BaseException as e:
        print(f"Town seed failed for {lat},{lng}: {e}", file=sys.stderr)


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


def admin_page(subs):
    """Who is signed up for which towns. Password is a key in the URL,
    /admin?key=..., checked against the ADMIN_KEY variable. Not linked
    from the public signup page."""
    import html
    towns = {}
    for s in subs:
        towns.setdefault(s.get("town", "?"), []).append(s)
    total = len(subs)
    rows = []
    for town in sorted(towns):
        members = sorted(towns[town], key=lambda s: s.get("email", ""))
        rows.append(
            f"<h2>{html.escape(town)} ({len(members)})</h2><ul>"
            + "".join(
                f"<li>{html.escape(s.get('email', ''))}"
                + (f" <span class='when'>{html.escape(s.get('subscribed_at', '')[:10])}</span>" if s.get("subscribed_at") else "")
                + "</li>"
                for s in members
            )
            + "</ul>"
        )
    return f"""<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Turkey Alert subscribers</title>
<link rel="icon" href="data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 100 100%22><text y=%22.9em%22 font-size=%2290%22>🦃</text></svg>">
<style>
body {{ font-family: 'DM Sans', system-ui, sans-serif; font-size: 18px; line-height: 28px; color: #282220; background: #faf6ef; margin: 0; padding: 48px 16px; }}
.card {{ max-width: 560px; margin: 0 auto; background: #fffdf8; border: 1px solid #e8ddd0; border-radius: 20px; padding: 32px 28px; }}
h1 {{ font-size: 28px; margin: 0 0 8px; }} h2 {{ font-size: 20px; margin: 24px 0 4px; }}
ul {{ margin: 0; padding-left: 20px; }} li {{ margin-bottom: 2px; }}
.when {{ color: #6b6560; font-size: 14px; }}
</style></head>
<body><div class="card">
<h1>Subscribers</h1>
<p>{total} signup{'s' if total != 1 else ''} across {len(towns)} town{'s' if len(towns) != 1 else ''}.</p>
{"".join(rows) if rows else "<p>No signups yet.</p>"}
</div></body></html>"""


def page(message="", selected=DEFAULT_TOWN, email="", title=None,
         description=None, og_description=None, canonical_url=None,
         extra_faq=None, extra_section="", show_faq_heading=True,
         heading=None):
    import html
    email = html.escape(email, quote=True)
    if title is None:
        title = "Turkey Alert | Get Notified When a Wild Turkey Is Spotted Near You"
    if description is None:
        description = "Get an email when a Wild Turkey is reported on eBird within 25 miles of your town. Free wild turkey sighting alerts for any town in the US."
    if og_description is None:
        og_description = "Get an email when a Wild Turkey is reported on eBird within 25 miles of your town. Free alerts for any town in the US."
    if canonical_url is None:
        canonical_url = "https://turkeyalert.com/"
    if heading is None:
        heading = "Turkey Alert"
    extra_faq = extra_faq or []
    extra_faq_html = "".join(
        f"<details>\n<summary>{html.escape(q)}</summary>\n<p>{html.escape(a)}</p>\n</details>\n"
        for q, a in extra_faq
    )
    if extra_faq:
        extra_json = json.dumps({
            "@context": "https://schema.org",
            "@type": "FAQPage",
            "mainEntity": [
                {"@type": "Question", "name": q,
                 "acceptedAnswer": {"@type": "Answer", "text": a}}
                for q, a in extra_faq
            ],
        })
        extra_faq_jsonld = f'<script type="application/ld+json">\n{extra_json}\n</script>'
    else:
        extra_faq_jsonld = ""
    faq_heading_html = "<h2>Questions</h2>\n" if show_faq_heading else ""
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
<meta property="og:type" content="website">
<meta property="og:site_name" content="Turkey Alert">
<meta property="og:title" content="{title}">
<meta property="og:description" content="{og_description}">
<meta property="og:url" content="{canonical_url}">
<meta name="twitter:card" content="summary">
<meta name="twitter:title" content="{title}">
<meta name="twitter:description" content="{og_description}">
{FAQ_JSONLD}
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
.sightings {{ margin-top: 28px; }}
.sightings h2 {{ font-family: 'Switzer', Arial, sans-serif; font-size: 22px; margin: 16px 0 4px; }}
.sightings ul {{ margin: 8px 0; padding-left: 20px; }}
.sightings li {{ margin: 6px 0; font-size: 15px; line-height: 1.5; }}
</style></head>
<body>
<div class="card">
<h1><span class="turkey">🦃</span>{heading}</h1>
<p>Get an email when a Wild Turkey is reported on eBird within 25 miles of each town or ZIP code you pick.</p>
<p class="note">Turkeys are rare, so most weeks are quiet. Then one struts into town and you'll be the first to know.</p>
{message}
<form method="post" action="/subscribe">
<label for="email">Email</label>
<input type="email" id="email" name="email" placeholder="you@example.com" value="{email}" required>
<label for="town">Town</label>
<select id="town" name="town">
{town_options(selected)}
</select>
<label for="custom_town">Or any other town</label>
<input type="text" id="custom_town" name="custom_town" placeholder="e.g. Asheville, NC">
<label for="zip_code">Or a ZIP code</label>
<input type="text" id="zip_code" name="zip_code" placeholder="e.g. 30075" inputmode="numeric" autocomplete="postal-code">
<button type="submit">Notify me</button>
</form>
{extra_section}<div class="faq">
{faq_heading_html}{extra_faq_html}<details>
<summary>How can I find wild turkeys near me?</summary>
<p>Wild turkeys are reported by birders on eBird. Leave your email above and Turkey Alert will email you when one is reported within 25 miles of your town.</p>
</details>
<details>
<summary>How do I get notified when a wild turkey is spotted near me?</summary>
<p>Sign up with your email and pick your town or enter your ZIP code. Every 30 minutes Turkey Alert checks eBird for new Wild Turkey sightings near you, and emails you when one shows up.</p>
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
<p>Turkeys are rare, and alerts only come from sightings birders post on eBird within 25 miles of your town. Most weeks there is nothing to report.</p>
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
</div>
{EBIRD_ATTRIBUTION_HTML}
<p class="madeby">Made by <a href="https://www.danstaub.com">Dan Staub</a></p>
</div>
</body></html>
"""


CAMBRIDGE_FAQ = [
    ("Where are wild turkeys seen in Cambridge, MA?",
     "Around Harvard Square and Harvard Yard, along Massachusetts Avenue, and on residential side streets between Harvard and Central Square. Sightings cluster where there is open grass and foot traffic."),
    ("Why are there so many wild turkeys in Cambridge?",
     "Turkeys were reintroduced across Massachusetts starting in the 1970s and adapted well to city life. The state now has an estimated 30,000 to 35,000 wild turkeys, and roughly half of the wild turkeys in the US live in cities or suburbs."),
]

_SIGHTINGS_CACHE = {}
_SIGHTINGS_TTL = 1800  # 30 minutes, matches the poll interval


def _display_loc(loc_name, town):
    """Town-level location for display. eBird location names can contain
    street addresses, so anything that looks like one falls back to the
    town. Coordinates are never shown."""
    loc_name = loc_name or ""
    if re.match(r"^\d+\s", loc_name):
        return town
    if re.search(r"\b\d+\s+\S+\s+(St|Street|Ave|Avenue|Ln|Lane|Rd|Road|Dr|Drive|Ct|Court|Way|Blvd)\b", loc_name):
        return town
    return loc_name or town


def fetch_recent_sightings(lat, lng):
    """Recent Wild Turkey observations near a town, from eBird. Returns a
    list of observations or []. Never raises: no key, a failed fetch, or
    no sightings all mean the section is simply left off the page."""
    api_key = os.environ.get("EBIRD_API_KEY", "")
    if not api_key:
        return []
    url = (
        "https://api.ebird.org/v2/data/obs/geo/recent/wiltur"
        f"?lat={lat}&lng={lng}&dist=40&back=7"
        "&maxResults=5&includeProvisional=false"
    )
    req = urllib.request.Request(url, headers={"x-ebirdapitoken": api_key, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.load(resp)
    except Exception as e:
        print(f"eBird sightings fetch failed for {lat},{lng}: {e}", file=sys.stderr)
        return []


def sightings_html(town, lat, lng):
    """'Recently spotted near <town>' section, or '' when there is nothing
    to show. Cached 30 minutes per town."""
    import html
    from datetime import datetime
    now = time.time()
    cached = _SIGHTINGS_CACHE.get(town)
    if cached and now - cached[0] < _SIGHTINGS_TTL:
        obs_list = cached[1]
    else:
        obs_list = fetch_recent_sightings(lat, lng)
        _SIGHTINGS_CACHE[town] = (now, obs_list)
    if not obs_list:
        return ""
    items = []
    for o in obs_list[:5]:
        count = o.get("howMany") or 1
        loc = _display_loc(o.get("locName", ""), town)
        try:
            d = datetime.strptime(o.get("obsDt", "")[:10], "%Y-%m-%d")
            when = f"{d.strftime('%b')} {d.day}, {d.year}"
        except (ValueError, TypeError):
            when = "recently"
        noun = "Wild Turkeys" if count != 1 else "Wild Turkey"
        items.append(f"<li><strong>{count} {noun}</strong> at {html.escape(loc)}, {when}.</li>")
    body = "\n".join(items)
    return (
        f'<div class="sightings">\n<h2>Recently spotted near {html.escape(town)}</h2>\n<ul>\n{body}\n</ul>\n'
        f'<p class="note">Spotted by birders on eBird in the last 7 days.</p>\n</div>\n'
    )


def town_page_cambridge():
    """The Cambridge, MA programmatic page: the exact live page, with
    Cambridge preselected, Cambridge-specific search tags, Cambridge
    FAQ entries, and recent sightings near Cambridge."""
    return page(
        selected="Cambridge, MA",
        title="Wild Turkey Sightings in Cambridge, MA | Turkey Alert",
        description="Cambridge has some of the boldest urban turkeys in the country. Get a free email alert when a wild turkey is reported on eBird within 25 miles of Cambridge, MA.",
        og_description="Get a free email alert when a wild turkey is reported on eBird within 25 miles of Cambridge, MA.",
        canonical_url="https://turkeyalert.com/towns/cambridge-ma",
        extra_faq=CAMBRIDGE_FAQ,
        extra_section=sightings_html("Cambridge, MA", 42.3656347, -71.1040018),
        show_faq_heading=False,
        heading="Turkey Alert in Cambridge, MA",
    )


class Handler(BaseHTTPRequestHandler):
    def _send(self, html, status=200):
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(html.encode())

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/robots.txt":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"User-agent: *\nAllow: /\nSitemap: https://turkeyalert.com/sitemap.xml\n")
            return
        if parsed.path == "/sitemap.xml":
            self.send_response(200)
            self.send_header("Content-Type", "application/xml; charset=utf-8")
            self.end_headers()
            self.wfile.write(b'<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n<url><loc>https://turkeyalert.com/</loc><changefreq>weekly</changefreq></url>\n<url><loc>https://turkeyalert.com/towns/cambridge-ma</loc><changefreq>weekly</changefreq></url>\n</urlset>\n')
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
            subs = load_subscribers()
            kept = [s for s in subs if s.get("email", "").lower() != email]
            if len(kept) != len(subs):
                save_subscribers(kept)
                msg = f"<p><strong>{email}</strong> is unsubscribed. No more turkey alerts.</p>"
            else:
                msg = "<p>That email was not on the list.</p>"
            return self._send(page(msg))
        if parsed.path == "/towns/cambridge-ma":
            return self._send(town_page_cambridge())
        if parsed.path.startswith("/towns/"):
            return self._send("Not found", 404)
        # Prefill the email box when the link came from an alert email,
        # so adding another town is just pick a town and submit.
        prefill = urllib.parse.parse_qs(parsed.query).get("email", [""])[0].strip()
        if not EMAIL_RE.match(prefill):
            prefill = ""
        return self._send(page(email=prefill))

    def do_POST(self):
        if urllib.parse.urlparse(self.path).path != "/subscribe":
            return self._send("Not found", 404)
        length = int(self.headers.get("Content-Length", 0))
        fields = urllib.parse.parse_qs(self.rfile.read(length).decode())
        email = fields.get("email", [""])[0].lower().strip()
        town = fields.get("town", [DEFAULT_TOWN])[0]
        custom = fields.get("custom_town", [""])[0].strip()
        zip_code = fields.get("zip_code", [""])[0].strip()
        if not EMAIL_RE.match(email):
            return self._send(page("<p><strong>That does not look like an email address.</strong></p>"), 400)

        # A ZIP code wins over a typed town or the dropdown: it resolves
        # to the same "Town, ST" the other paths produce, so alerts read
        # the same either way.
        zip_used = ""
        if zip_code:
            import html
            m = ZIP_RE.match(zip_code)
            if not m:
                return self._send(
                    page(f"<p><strong>'{html.escape(zip_code)}' does not look like a ZIP code.</strong> Enter 5 digits, like 30075.</p>"),
                    400,
                )
            found = geocode_zip(m.group(1))
            if not found:
                return self._send(
                    page(f"<p><strong>Could not find ZIP code '{m.group(1)}'.</strong> Check the digits and try again.</p>"),
                    400,
                )
            town_name, lat, lng = found
            zip_used = m.group(1)
        elif custom:
            found = geocode_town(custom)
            if not found:
                return self._send(
                    page(f"<p><strong>Could not find '{custom}'.</strong> Try a town and state, like Asheville, NC.</p>"),
                    400,
                )
            town_name, lat, lng = found
            # Shorten Nominatim's long display name to "Town, State" when possible.
            # The county sits between town and state ("Madison, Morgan County,
            # Georgia, ..."), so skip a county part.
            parts = [p.strip() for p in town_name.split(",")]
            state_parts = [p for p in parts[1:] if not p.endswith("County")]
            town_name = f"{parts[0]}, {state_parts[0]}" if state_parts else parts[0]
        else:
            lat, lng = TOWNS.get(town, TOWNS[DEFAULT_TOWN])
            town_name = town

        subs = load_subscribers()
        existing = [s for s in subs if s.get("email", "").lower() == email]
        # Same town (same coordinates) already on file for this email
        same_town = [s for s in existing
                     if round(float(s.get("lat") or 0), 4) == round(lat, 4)
                     and round(float(s.get("lng") or 0), 4) == round(lng, 4)]
        if same_town:
            msg = f"<p><strong>You're already in for {town_name}, {email}.</strong> Want another town too? Sign up again with the same email.</p>"
        else:
            from datetime import datetime, timezone
            record = {
                "email": email, "town": town_name, "lat": lat, "lng": lng, "dist_km": 40,
                "subscribed_at": datetime.now(timezone.utc).isoformat(),
            }
            if zip_used:
                record["zip"] = zip_used
            subs.append(record)
            save_subscribers(subs)
            welcome_sent = send_welcome_email(email, town_name)
            towns = [s.get("town") for s in subs if s.get("email", "").lower() == email]
            if len(towns) > 1:
                town_list = ", ".join(towns)
                msg = (f"<p><strong>Added {town_name}, {email}.</strong> You will now get alerts for {town_list}. "
                       f"Want another town too? Sign up again with the same email.</p>")
            elif welcome_sent:
                msg = (f"<p><strong>You're in, {email}.</strong> You will get an email the next time a Wild Turkey "
                       f"is reported near {town_name}. A welcome email is on its way. "
                       f"Want another town too? Sign up again with the same email.</p>")
            else:
                msg = (f"<p><strong>You're in, {email}.</strong> You will get an email the next time a Wild Turkey "
                       f"is reported near {town_name}. "
                       f"Want another town too? Sign up again with the same email.</p>")
        # Seed this town now, so the next poll does not email sightings
        # from days ago. Best effort, never blocks the signup response.
        seed_town(lat, lng)
        # Keep their email filled in on the confirmation page, so adding
        # another town is just pick a town and submit.
        return self._send(page(msg, selected=town_name if town_name in TOWNS else DEFAULT_TOWN, email=email))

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


if __name__ == "__main__":
    print(f"Turkey alert signup running on http://localhost:{PORT}")
    if os.environ.get("DISABLE_POLLER", "") != "1":
        threading.Thread(target=poll_loop, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
