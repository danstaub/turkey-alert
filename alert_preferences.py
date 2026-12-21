"""Email preferences and durable daily-recap delivery state."""
import hashlib
import hmac
import json
import os
import tempfile
import threading
import urllib.parse

FREQUENCIES = ("instant", "daily")
DATA_LOCK = threading.RLock()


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
                            "last_checked": account.get("last_checked")}
        atomic_json(path, state)

