# Deploying Turkey Alert

Live at https://turkeyalert.com. The code lives at https://github.com/danstaub/turkey-alert.

## What it needs

- An eBird API key, free at https://ebird.org/api/keygen
- A Resend account and API key, at https://resend.com/api-keys
- `danstaub.com` verified in Resend, Domains > Add Domain, with the SPF and DKIM records Resend gives you added at the DNS host. Until that is done, Resend can only email your own account address.
- These variables set on the host:

  ```
  EBIRD_API_KEY
  RESEND_API_KEY
  FROM_EMAIL=dan@danstaub.com
  APP_URL=https://turkeyalert.com
  ```

  Optional: `POLL_INTERVAL_SECONDS` (default 1800), `SUBSCRIBERS_FILE`, `STATE_FILE`, `PORT`.

`.gitignore` excludes `.env` and `seen.json`. Real keys never go in the repo.

## Railway

One web service, nothing else. Deploy from the GitHub repo, set the variables above, and add the custom domain `turkeyalert.com` under Settings > Networking, then add the CNAME Railway gives you at your DNS host.

The poller runs inside `server.py` itself, every 30 minutes, in the same container as the signup page. There is no separate cron service, and there should not be one: Railway gives each service its own filesystem, and a separate service would find zero subscribers every run.

Subscribers and alert state live on disk, so the service needs a volume, or a redeploy wipes the list:

- Add a volume to the web service, mount path `/data`, 1 GB.
- Set `SUBSCRIBERS_FILE=/data/subscribers.json` and `STATE_FILE=/data/seen.json` on that same service.

## Fly.io

`fly launch` uses the Dockerfile. Set the same variables as secrets, add the custom domain with `fly certs add turkeyalert.com`, and add the DNS records Fly gives you. The poller runs inside `server.py`, so the app is just `python3 server.py`, no separate scheduled machine.

## A VPS

Copy the files, run `python3 server.py` behind nginx or Caddy, and point `turkeyalert.com` at it. Same as above, the poller runs in-process. Only schedule `turkey_alert.py` separately if `DISABLE_POLLER=1` is set, and only on the same filesystem as `subscribers.json` and `seen.json`:

```
*/30 * * * * cd /path/to/turkey-alert && /usr/bin/python3 turkey_alert.py >> turkey-alert.log 2>&1
```

## Checking it works

- Visit https://turkeyalert.com and sign up with a test email. The confirmation page should say you are in, and a welcome email should arrive.
- `python3 turkey_alert.py --test` prints a sample alert email without sending anything.
- `python3 turkey_alert.py --seed` marks current sightings as seen without sending anything. New towns are seeded automatically on signup, so this is only needed for the very first run.

Resend's free tier is 3,000 emails a month and 100 a day. Each sighting is one email per subscriber in that town.

Alert map PNGs are stored in `alert-maps/` next to `SUBSCRIBERS_FILE` (on Railway, `/data/alert-maps/`) and served as inline HTTPS images. Set `ALERT_MAP_DIR` to override the directory if necessary. Keep it on persistent storage; deleting these files breaks images in older emails. If rendering or storage fails, the alert still includes its map link. The image URLs contain no recipient identifiers.

## Alert frequency

New and existing subscribers may choose every sighting or one daily recap
across all their towns. Existing accounts default to every sighting. New
alerts and welcome emails contain a signed preference-page link; changes
require confirming the form. Recaps are scheduled at 5 PM in the first subscribed town's timezone,
independently of the individual-sighting poll. They show source reports with
observation times in the preceding 24 hours, only sending if there are
sightings. Date-only reports overlapping the window are labeled time unknown.
Every recap contains one map with numbered pins for public coordinates.

`daily_recaps.json` is persisted beside `STATE_FILE` (normally
`/data/daily_recaps.json`). Keep it with `seen.json` across deployments.
Optional `PREFERENCE_SECRET` is a stable random signing secret; otherwise
the existing RESEND_API_KEY (or ADMIN_KEY if unset) signs preference links.
Rotating the signing secret invalidates older links, not preferences.

## Resend Contacts

If contact synchronization logs HTTP 401 while email sending succeeds, create a Resend Full Access key and set it as `RESEND_CONTACTS_API_KEY` on Railway. Keep the original sending key unchanged. A one-time startup backfill creates only missing active subscriber contacts, verifies the resulting list, and records successful completion beside the subscriber file. It never sends emails or updates an existing Resend contact.

A one-time operator-requested daily opt-in can be applied via `DAILY_RECAP_OPT_IN_EMAIL` and is recorded on the volume so later subscriber changes are honored.
