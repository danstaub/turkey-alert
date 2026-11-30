# Deploying Turkey Alert

Live at https://alerts.danstaub.com. The code lives at https://github.com/danstaub/turkey-alert.

## What it needs

- An eBird API key, free at https://ebird.org/api/keygen
- A Resend account and API key, at https://resend.com/api-keys
- `danstaub.com` verified in Resend, Domains > Add Domain, with the SPF and DKIM records Resend gives you added at the DNS host. Until that is done, Resend can only email your own account address.
- These variables set on the host:

  ```
  EBIRD_API_KEY
  RESEND_API_KEY
  FROM_EMAIL=dan@danstaub.com
  APP_URL=https://alerts.danstaub.com
  ```

  Optional: `POLL_INTERVAL_SECONDS` (default 1800), `SUBSCRIBERS_FILE`, `STATE_FILE`, `PORT`.

`.gitignore` excludes `.env` and `seen.json`. Real keys never go in the repo.

## Railway

One web service, nothing else. Deploy from the GitHub repo, set the variables above, and add the custom domain `alerts.danstaub.com` under Settings > Networking, then add the CNAME Railway gives you at your DNS host.

The poller runs inside `server.py` itself, every 30 minutes, in the same container as the signup page. There is no separate cron service, and there should not be one: Railway gives each service its own filesystem, and a separate service would find zero subscribers every run.

Subscribers and alert state live on disk, so the service needs a volume, or a redeploy wipes the list:

- Add a volume to the web service, mount path `/data`, 1 GB.
- Set `SUBSCRIBERS_FILE=/data/subscribers.json` and `STATE_FILE=/data/seen.json` on that same service.

## Fly.io

`fly launch` uses the Dockerfile. Set the same variables as secrets, add the custom domain with `fly certs add alerts.danstaub.com`, and add the DNS records Fly gives you. The poller runs inside `server.py`, so the app is just `python3 server.py`, no separate scheduled machine.

## A VPS

Copy the files, run `python3 server.py` behind nginx or Caddy, and point `alerts.danstaub.com` at it. Same as above, the poller runs in-process. Only schedule `turkey_alert.py` separately if `DISABLE_POLLER=1` is set, and only on the same filesystem as `subscribers.json` and `seen.json`:

```
*/30 * * * * cd /path/to/turkey-alert && /usr/bin/python3 turkey_alert.py >> turkey-alert.log 2>&1
```

## Checking it works

- Visit https://alerts.danstaub.com and sign up with a test email. The confirmation page should say you are in, and a welcome email should arrive.
- `python3 turkey_alert.py --test` prints a sample alert email without sending anything.
- `python3 turkey_alert.py --seed` marks current sightings as seen without sending anything. New towns are seeded automatically on signup, so this is only needed for the very first run.

Resend's free tier is 3,000 emails a month and 100 a day. Each sighting is one email per subscriber in that town.
