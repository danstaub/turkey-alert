"""One-time live signup/Contacts integration check with isolated storage.

This deliberately suppresses welcome mail, geocoding, and sighting seeding.
The HTTP signup and real production Contacts API call are not mocked.
"""
import json
import os
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from unittest.mock import patch

from alert_preferences import atomic_json, read_json
from contact_backfill import ContactAPI, CONTACTS_URL, USER_AGENT
import server


def log(message):
    print("CONTACT_SIGNUP_SMOKE " + message, file=sys.stderr, flush=True)


def delete_test_contact(api, email):
    if not api.exists(email):
        return True
    contact = api.request("/" + urllib.parse.quote(email, safe=""))
    if contact.get("email", "").lower() != email:
        raise RuntimeError("Test contact email mismatch")
    contact_id = contact["id"]
    request = urllib.request.Request(CONTACTS_URL + "/" + urllib.parse.quote(contact_id, safe=""),
        headers={"Authorization": "Bearer " + api.key, "User-Agent": USER_AGENT},
        method="DELETE")
    time.sleep(0.7)
    with urllib.request.urlopen(request, timeout=15) as response:
        json.load(response)
    time.sleep(0.7)
    return not api.exists(email)


def main():
    key = os.environ.get("RESEND_CONTACTS_API_KEY")
    if not key:
        return
    directory = os.path.dirname(os.path.abspath(server.SUBSCRIBERS_FILE))
    marker = os.path.join(directory, ".contact_signup_smoke_20261221.json")
    state = read_json(marker, {})
    if state.get("complete"):
        return
    api = ContactAPI(key)
    # Recover and remove an isolated test contact if a prior attempt
    # was interrupted. This marker is never used for real subscribers.
    prior = state.get("email")
    if prior:
        if not prior.startswith("turkeyalert-smoke-") or not prior.endswith("@example.com"):
            raise RuntimeError("Unexpected smoke-test address")
        if not delete_test_contact(api, prior):
            raise RuntimeError("Prior test contact cleanup failed")
    email = f"turkeyalert-smoke-{uuid.uuid4().hex}@example.com"
    if api.exists(email):
        raise RuntimeError("Test address unexpectedly exists")
    atomic_json(marker, {"email": email, "complete": False})
    threads = []
    sync = server.sync_resend_contact

    def record_sync(address, *args, **kwargs):
        thread = sync(address, *args, **kwargs)
        threads.append(thread)
        return thread

    verified = False
    clean = False
    try:
        with tempfile.TemporaryDirectory() as temp:
            isolated_file = str(Path(temp) / "subscribers.json")
            with patch.object(server, "SUBSCRIBERS_FILE", isolated_file), \
                 patch.object(server, "geocode_town", return_value=("Arvada, CO", 39.8, -105.1)), \
                 patch.object(server, "choose_radius", return_value=40), \
                 patch.object(server, "seed_town"), \
                 patch.object(server, "send_welcome_email", return_value=False), \
                 patch.object(server, "sync_resend_contact", side_effect=record_sync):
                httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
                web = threading.Thread(target=httpd.serve_forever, daemon=True)
                web.start()
                try:
                    form = urllib.parse.urlencode({"email": email, "place": "Arvada, CO", "frequency": "instant"}).encode()
                    url = f"http://127.0.0.1:{httpd.server_port}/subscribe"
                    with urllib.request.urlopen(urllib.request.Request(url, data=form), timeout=10) as response:
                        if response.status != 200:
                            raise RuntimeError("Signup HTTP status not 200")
                        response.read()
                    if [record.get("email") for record in server.load_subscribers()] != [email]:
                        raise RuntimeError("Signup did not create the isolated subscriber")
                    if len(threads) != 1:
                        raise RuntimeError("Signup did not invoke contact synchronization exactly once")
                    threads[0].join(timeout=35)
                    if threads[0].is_alive():
                        raise RuntimeError("Contact sync did not finish")
                    time.sleep(0.7)
                    verified = api.exists(email)
                    if not verified:
                        raise RuntimeError("Test signup contact missing from Resend")
                    log("verified: HTTP signup saved subscriber and created Resend contact")
                finally:
                    httpd.shutdown()
                    httpd.server_close()
    finally:
        clean = delete_test_contact(api, email)
        log(f"test contact cleanup verified={clean}")
        if verified and clean:
            atomic_json(marker, {"complete": True})
            log("SUCCESS signup_contact_verified=true cleanup_verified=true welcome_email_sent=false")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        status = getattr(error, "code", None)
        log(f"FAILED type={type(error).__name__} status={status}")
        sys.exit(1)
