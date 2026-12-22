# Turkey Alert

Wild turkeys show up on eBird, and most of the time nobody you know ever hears about it. This fixes that.

Leave your email, pick a town or enter your ZIP code, and you get one email when a Wild Turkey is reported on eBird within 25 miles of that town. That is the whole app. No account, no feed, no noise. Turkeys are rare in most towns, so most weeks you will hear nothing at all.

Want more than one town? Use the same email again and pick another. One email address, as many towns as you want.

Made by [Dan Staub](https://www.danstaub.com).

Data from [eBird.org](https://ebird.org). Bird sightings data provided by eBird, Cornell Lab of Ornithology. This service is not endorsed by the Cornell Lab of Ornithology.

## How it works

Every 30 minutes it asks eBird for recent Wild Turkey sightings near each town someone signed up for, last 7 days, within 25 miles (40 km). If a sighting is new, it emails everyone signed up for that town. One email per sighting.

A town you just signed up for does not dump a week of old sightings on you. The first check just marks what is already out there as seen, and you only hear about what shows up after that.

Instant alerts use a mobile-first Sighting Card with the count, date, readable location, an optional pinned map of public coordinates, and one source button linking directly to eBird or iNaturalist. Map images are generated from USGS The National Map with a simplified map and branded sighting marker, hosted by Turkey Alert, and displayed as a regular email image without an attachment. No additional API key is required. If rendering fails, the sighting details and original source link still work. Obscured or private iNaturalist coordinates are not pinned. Install Pillow locally (`python3 -m pip install "Pillow>=11.3,<13"`) for map rendering; the Docker image installs it automatically. Run `python3 -m unittest test_alert_maps` for offline map/email tests.

Every alert email has an unsubscribe link, which takes you off every town at once, and a link to add another town. That link opens the signup page with your email already filled in.

To see who signed up for which towns, open /admin?key=... with the key from the ADMIN_KEY variable. It lists every signup grouped by town. It is not linked from the signup page.

It runs on Resend's free tier, 3,000 emails a month and 100 a day, which is plenty. One sighting costs one email per subscriber.

## The files

- `server.py` - the signup page, plus the poller running inside it. Pillow is used for optional alert map rendering.
- `turkey_alert.py` - the poller on its own, if you would rather run it separately.
- `subscribers.json` - who signed up, one row per email and town.
- `seen.json` - sightings already emailed about, and towns already seeded.
- `.env.example` - copy it to `.env` and fill it in.

## eBird, and the fine print

The sightings come from eBird, and eBird asks that you say so wherever the data shows up. The signup page and this page carry the full version. Instant emails identify the source in their source button, linking directly to the original eBird checklist or iNaturalist observation.

No eBird logo anywhere. The emails include a short summary, a link back to the original checklist, and a map when public coordinates are available.

This is free and non-commercial. If you wanted to charge for it, sell the data, or use it for a for-profit business, you would need written permission from the Cornell Lab of Ornithology first: ebird@cornell.edu.

API keys live on the server, never in this repo. Do not share your eBird API key with anyone.

## Running it

Live at https://turkeyalert.com.

To run it yourself:

1. In Resend, add `danstaub.com` as a domain and add the SPF and DKIM records it gives you to your DNS. That is what lets you email strangers. The test sender `onboarding@resend.dev` can only email your own address.
2. Get an eBird API key, free at https://ebird.org/api/keygen, and a Resend API key at https://resend.com/api-keys.
3. Copy `.env.example` to `.env` and set `EBIRD_API_KEY`, `RESEND_API_KEY`, `FROM_EMAIL`, and `APP_URL`. `POLL_INTERVAL_SECONDS` defaults to 1800.
4. Run `python3 server.py` on a server that stays up, a $5 VPS, Railway, or Fly.io. The poller runs inside that process, so you do not need a separate cron. If you do want the poller on its own, set `DISABLE_POLLER=1` and schedule `turkey_alert.py` on the same filesystem as `subscribers.json` and `seen.json`.

Locally:

```bash
python3 server.py                 # signup page on http://localhost:8000
python3 turkey_alert.py --seed    # first run only: mark current sightings seen, send nothing
python3 turkey_alert.py           # check once, email subscribers on new sightings
python3 turkey_alert.py --dry-run # show who would be emailed, send nothing
python3 turkey_alert.py --test    # print a sample alert email, send nothing
```

Two things worth knowing: eBird's `back` parameter caps at 30 days, and its geo search caps the radius at 50 km. And this is single opt-in, so anyone can sign up any email address. If this ever grows past a small fun list, it should ask people to confirm their email first.
