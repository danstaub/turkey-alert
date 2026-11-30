# Turkey Alert

A little public app: anyone leaves their email, picks a town, and they get an email when a Wild Turkey is reported on eBird within 25 miles of that town. One email address can sign up for as many towns as it wants.

Made by [Dan Staub](https://www.danstaub.com).

Data from [eBird.org](https://ebird.org). Bird sightings data provided by eBird, Cornell Lab of Ornithology. This service is not endorsed by the Cornell Lab of Ornithology.

## Files

- `server.py` - signup page (stdlib only, no dependencies). Serves the form, stores signups in `subscribers.json`, handles unsubscribe links, and runs the poller in-process every 30 minutes.
- `turkey_alert.py` - the poller. Checks eBird, dedupes by checklist ID in `seen.json`, emails subscribers via Resend.
- `subscribers.json` - the signup list. One entry per email and town, with a signup date.
- `seen.json` - checklist IDs already alerted, plus towns that have been seeded.
- `.env.example` - copy to `.env` and fill in.

## How it works

- eBird: `GET /v2/data/obs/geo/recent/wiltur` per town, 25-mile (40 km) radius, last 7 days, `includeProvisional=false`
- Email: Resend `POST https://api.resend.com/emails`, one call per subscriber, unsubscribe link in every email
- Cost: $0 on Resend's free tier, 3,000 emails/month, 100/day. Each sighting costs one email per subscriber, so 20 subscribers and 1 sighting is 20 emails. Turkeys are rare in most towns, so this stays well inside free.
- New towns are seeded on signup and on first poll: current sightings are marked as seen and nothing is sent, so a new subscriber only gets sightings reported after they signed up.
- Alert emails include a link to add another town. It opens the signup page with the subscriber's email already filled in.

## eBird attribution and terms

The eBird API Terms of Use, Section 3, Attribution, say:

> You agree to attribute eBird.org as the source of the data accessed via the API wherever it is used or displayed. Whenever possible, please accompany this with a link back to eBird.org.

Source: https://www.birds.cornell.edu/home/ebird-api-terms-of-use/

The signup page and this README carry the full attribution:

- "Data from eBird.org" with a link to https://ebird.org
- "Bird sightings data provided by eBird, Cornell Lab of Ornithology."
- "This service is not endorsed by the Cornell Lab of Ornithology."

Emails carry a short version, "Sightings from eBird.org", plus a note encouraging readers to post their own sightings on eBird.

No eBird logo is used. Only alert summaries are sent, with a link to the original checklist on eBird.org. The original data is not republished or redistributed in its original format.

This service is free and non-commercial. The eBird API Terms of Use grant use for non-commercial purposes only. Commercial use, charging for alerts, selling the data, or using it for a for-profit entity, needs prior written permission from the Cornell Lab of Ornithology: ebird@cornell.edu.

API keys are kept server side, never in the repo. Do not share your eBird API key with any third party.

## Setup: alerts.danstaub.com

1. **Resend domain:** in Resend, Domains > Add Domain, enter `danstaub.com`. Add the SPF and DKIM records Resend gives you at your DNS host. That is what lets you email strangers, the test sender `onboarding@resend.dev` can only email your own account address.
2. **Keys:** eBird API key, free at https://ebird.org/api/keygen. Resend API key at https://resend.com/api-keys.
3. **Config:** copy `.env.example` to `.env`, set `EBIRD_API_KEY`, `RESEND_API_KEY`, `FROM_EMAIL=dan@danstaub.com`, `APP_URL=https://alerts.danstaub.com`. Optional: `POLL_INTERVAL_SECONDS` (default 1800), `SUBSCRIBERS_FILE`, `STATE_FILE`.
4. **Host it:** this needs a server that stays up, a $5 VPS, Railway, or Fly.io all work. Point `alerts.danstaub.com` at it and run `python3 server.py`. The poller runs inside that same process, so do not run a separate cron for it. To run the poller on its own, set `DISABLE_POLLER=1` and schedule `turkey_alert.py` separately, on the same filesystem as `subscribers.json` and `seen.json`:
   ```
   */30 * * * * cd /path/to/turkey-alert && /usr/bin/python3 turkey_alert.py >> turkey-alert.log 2>&1
   ```

## Run locally

```bash
python3 server.py                 # signup page on http://localhost:8000, poller runs in-process
python3 turkey_alert.py --seed    # first run only: mark current sightings seen, send nothing
python3 turkey_alert.py           # check once, email subscribers on new sightings
python3 turkey_alert.py --dry-run # show who would be emailed, send nothing
python3 turkey_alert.py --test    # render a sample alert email, send nothing
```

## Notes

- eBird's `back` parameter caps at 30 days, and the geo endpoint caps radius at 50 km.
- This is single opt-in. The unsubscribe link in every email removes that address from all its towns.
