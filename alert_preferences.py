"""Email preferences and durable daily-recap delivery state."""
import hashlib
import hmac
import json
import os
import tempfile
import threading
import urllib.parse
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

FREQUENCIES = ("instant", "daily")
DATA_LOCK = threading.RLock()
RECAP_ZONE = ZoneInfo("America/New_York")
RECAP_HOUR = 8


def read_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def atomic_json(path, value):
    """Do not expose partially written JSON to the poller or signup server."""
    directory = os.path.dirname(os.path.abspath(path))
    fd, temporary = tempfile.mkstemp(prefix=".turkey-alert-", dir=directory)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(value, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def frequency_for(subscribers, email):
    """An account's preference applies to all its towns. Legacy = instant."""
    matches = [s for s in subscribers if s.get("email", "").lower() == email.lower()]
    if not matches:
        return None
    return "daily" if any(s.get("frequency") == "daily" for s in matches) else "instant"


def preference_token(email):
    secret = (os.environ.get("PREFERENCE_SECRET") or os.environ.get("RESEND_API_KEY")
              or os.environ.get("ADMIN_KEY"))
    if not secret:
        return None
    return hmac.new(secret.encode(), ("turkey-alert:preferences:" + email.lower()).encode(),
                    hashlib.sha256).hexdigest()


def valid_token(email, token):
    expected = preference_token(email)
    return bool(expected and token and token.isascii() and hmac.compare_digest(expected, token))


def preferences_url(app_url, email):
    token = preference_token(email)
    if not token or not app_url:
        return ""
    return app_url.rstrip("/") + "/preferences?" + urllib.parse.urlencode({
        "email": email.lower(), "token": token,
    })


def recap_path(state_file):
    return os.path.join(os.path.dirname(os.path.abspath(state_file)), "daily_recaps.json")


def recap_due_day(now):
    local = now.astimezone(RECAP_ZONE)
    if local.time() >= time(RECAP_HOUR):
        return (local.date() + timedelta(days=1)).isoformat()
    return local.date().isoformat()


def enqueue_recap(path, email, observation, town, now=None):
    """Persist first, before the poller can mark the sighting seen."""
    now = now or datetime.now(timezone.utc)
    sid = observation.get("subId")
    if not sid:
        return
    key = str(sid)
    with DATA_LOCK:
        state = read_json(path, {})
        account = state.setdefault(email, {"pending": {}})
        pending = account.setdefault("pending", {})
        if key in account.get("delivered", {}):
            return
        if key in pending:
            entry = pending[key]
            if town not in entry["towns"]:
                entry["towns"].append(town)
            else:
                return
        elif key in account.get("batch", {}).get("ids", []):
            return
        else:
            pending[key] = {"obs": observation, "towns": [town], "due": recap_due_day(now)}
        atomic_json(path, state)


def clear_recap(path, email, unsubscribe=False):
    with DATA_LOCK:
        state = read_json(path, {})
        account = state.get(email)
        if account is None:
            return
        if unsubscribe:
            del state[email]
        else:
            # Keep today's successful-send marker if someone switches twice.
            state[email] = {"pending": {}, "last_sent": account.get("last_sent"),
                            "delivered": account.get("delivered", {})}
        atomic_json(path, state)


def flush_recaps(path, current_frequency, build_payload, send_payload, now=None):
    """At most one nonempty digest per account per Eastern calendar day.

    Freeze a batch on disk before sending, so retries reuse its exact payload
    and provider idempotency key. Reports detected after 8am are due tomorrow.
    """
    now = now or datetime.now(timezone.utc)
    local = now.astimezone(RECAP_ZONE)
    if local.hour < RECAP_HOUR:
        return
    today = local.date().isoformat()
    with DATA_LOCK:
        emails = list(read_json(path, {}))
    for email in emails:
        with DATA_LOCK:
            state = read_json(path, {})
            account = state.get(email)
            if not account:
                continue
            frequency = current_frequency(email)
            if frequency != "daily":
                clear_recap(path, email, unsubscribe=frequency is None)
                continue
            if account.get("last_sent") == today:
                continue
            batch = account.get("batch")
            if not batch:
                pending = account.get("pending", {})
                ids = sorted(key for key, entry in pending.items() if entry["due"] <= today)
                if not ids:
                    continue
                entries = [pending[key] for key in ids]
                payload = build_payload(email, entries)
                key = hashlib.sha256(json.dumps([email, today, ids]).encode()).hexdigest()
                batch = {"ids": ids, "key": "daily-recap-" + key, "payload": payload}
                account["batch"] = batch
                atomic_json(path, state)
        # No global lock across the network request. The batch is already
        # persisted, and switches/unsubscribes can still be processed.
        result = send_payload(batch["payload"], batch["key"])
        if not result:
            continue
        with DATA_LOCK:
            state = read_json(path, {})
            account = state.get(email)
            if account and account.get("batch", {}).get("key") == batch["key"]:
                keep_after = (local.date() - timedelta(days=14)).isoformat()
                delivered = {k: day for k, day in account.get("delivered", {}).items()
                             if day >= keep_after}
                for key in batch["ids"]:
                    account.get("pending", {}).pop(key, None)
                    delivered[key] = today
                account["delivered"] = delivered
                account.pop("batch", None)
                account["last_sent"] = today
                atomic_json(path, state)
        print(f"Daily recap emailed to {email}: {len(batch['ids'])} sighting(s). Resend id: {result.get('id')}")
