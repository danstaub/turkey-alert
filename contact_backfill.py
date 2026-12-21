"""One-time repair for subscribers missing from the Resend Contacts list.

Only creates missing contacts; never sends emails, updates existing contacts,
changes subscription preferences, or writes subscriber/sighting data.
"""
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from alert_preferences import atomic_json

CONTACTS_URL = "https://api.resend.com/contacts"
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"


class ContactAPI:
    def __init__(self, key):
        self.key = key
        self.last_call = 0

    def request(self, suffix="", payload=None):
        body = None if payload is None else json.dumps(payload).encode()
        for attempt in range(4):
            time.sleep(max(0, self.last_call + 0.65 - time.monotonic()))
            self.last_call = time.monotonic()
            req = urllib.request.Request(CONTACTS_URL + suffix, data=body,
                headers={"Authorization": "Bearer " + self.key, "Content-Type": "application/json",
                         "User-Agent": USER_AGENT}, method="GET" if body is None else "POST")
            try:
                with urllib.request.urlopen(req, timeout=15) as result:
                    return json.load(result)
            except urllib.error.HTTPError as error:
                if error.code == 429 and attempt < 3:
                    try:
                        delay = float(error.headers.get("Retry-After", "2"))
                    except (ValueError, TypeError):
                        delay = 2
                    time.sleep(min(30, max(1, delay)))
                    continue
                raise

    def list_emails(self):
        emails = set()
        after = None
        while True:
            query = {"limit": 100}
            if after:
                query["after"] = after
            page = self.request("?" + urllib.parse.urlencode(query))
            rows = page["data"]
            for row in rows:
                if row.get("email"):
                    emails.add(row["email"].strip().lower())
            if not page.get("has_more"):
                return emails
            following = rows[-1].get("id") if rows else None
            if not following or following == after:
                raise RuntimeError("Contacts pagination did not advance")
            after = following

    def exists(self, email):
        try:
            self.request("/" + urllib.parse.quote(email, safe=""))
            return True
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return False
            raise

    def create(self, email):
        return self.request(payload={"email": email, "unsubscribed": False})


def fingerprint(email):
    return hashlib.sha256(email.encode()).hexdigest()[:16]


def repair_contacts(api, active_emails, marker_path, emit=print):
    if os.path.exists(marker_path):
        return None
    snapshot = active_emails()
    existing = api.list_emails()
    missing = snapshot - existing
    emit(f"CONTACT_BACKFILL starting subscribers={len(snapshot)} existing={len(snapshot & existing)} missing={len(missing)}")
    created = set()
    for email in sorted(missing):
        # Respect unsubscribes while the job runs. Never modify an existing
        # contact, including one that has opted out of marketing in Resend.
        if email not in active_emails():
            continue
        try:
            if api.exists(email):
                continue
            api.create(email)
            created.add(email)
        except urllib.error.HTTPError as error:
            if error.code in (401, 403):
                raise
            emit(f"CONTACT_BACKFILL create_error fingerprint={fingerprint(email)} HTTP={error.code}")
        except (OSError, ValueError) as error:
            emit(f"CONTACT_BACKFILL create_error fingerprint={fingerprint(email)} type={type(error).__name__}")
    # Independently read back contacts; don't claim success just from requests.
    verified = api.list_emails()
    still_active = active_emails()
    unverified = still_active - verified
    initially_missing_verified = missing & still_active & verified
    for email in sorted(initially_missing_verified):
        emit(f"CONTACT_BACKFILL verified_missing_contact fingerprint={fingerprint(email)}")
    summary = {"subscribers": len(still_active), "previously_present": len(still_active & existing),
               "created": len(created & verified), "initially_missing_verified": len(initially_missing_verified),
               "remaining": len(unverified)}
    emit("CONTACT_BACKFILL RESULT " + json.dumps(summary, sort_keys=True))
    if not unverified:
        atomic_json(marker_path, summary)
    return summary


def run_once(load_subscribers, subscribers_file):
    key = os.environ.get("RESEND_CONTACTS_API_KEY")
    if not key:
        return
    marker = os.path.join(os.path.dirname(os.path.abspath(subscribers_file)),
                          ".contacts_backfill_20261221.json")
    def active_emails():
        return {s["email"].strip().lower() for s in load_subscribers()
                if isinstance(s.get("email"), str) and "@" in s["email"]}
    def emit(message):
        print(message, file=sys.stderr, flush=True)
    try:
        repair_contacts(ContactAPI(key), active_emails, marker, emit)
    except urllib.error.HTTPError as e:
        emit(f"CONTACT_BACKFILL failed HTTP={e.code}")
    except Exception as e:
        emit(f"CONTACT_BACKFILL failed type={type(e).__name__}")
