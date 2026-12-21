"""Local-time, rolling 24-hour daily sighting recaps."""
import hashlib
import json
import sys
import time as clock
from collections import defaultdict
from datetime import datetime, time, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo

from alert_preferences import DATA_LOCK, atomic_json, frequency_for, read_json
from alert_maps import valid_coordinates

RECAP_HOUR = 17
UTC = timezone.utc
SCHEDULE_VERSION = 2


@lru_cache(maxsize=1)
def _finder():
    from timezonefinder import TimezoneFinder
    return TimezoneFinder(in_memory=True)


@lru_cache(maxsize=4096)
def timezone_at(lat, lng):
    point = valid_coordinates(lat, lng)
    if not point:
        raise ValueError("Cannot determine timezone without coordinates")
    name = _finder().timezone_at(lat=point[0], lng=point[1])
    if not name:
        raise ValueError("No timezone found for town")
    return ZoneInfo(name)


def subscriber_zone(rows):
    """One recap across all towns, at the first subscribed town's local time."""
    home = rows[0]
    return timezone_at(home["lat"], home["lng"])


def cutoff_for(now, zone):
    local_day = now.astimezone(zone).date()
    return datetime.combine(local_day, time(RECAP_HOUR), tzinfo=zone).astimezone(UTC)


def observation_window_match(obs, fallback_zone, start, end):
    """Filter actual reported observation time, not the poll detection time.

    Date-only reports cannot be assigned an exact time. Include overlapping
    reported dates, explicitly labeled time unknown in the digest.
    """
    raw = str(obs.get("observed_at") or obs.get("obsDt") or "").strip()
    if not raw:
        return False, False
    try:
        point = valid_coordinates(obs.get("lat"), obs.get("lng"))
        zone = timezone_at(*point) if point else fallback_zone
        if len(raw) == 10:
            day = datetime.fromisoformat(raw).date()
            first = datetime.combine(day, time(), tzinfo=zone).astimezone(UTC)
            last = datetime.combine(day + timedelta(days=1), time(), tzinfo=zone).astimezone(UTC)
            return first <= end and last > start, True
        when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if when.tzinfo is None:
            when = when.replace(tzinfo=zone)
        when = when.astimezone(UTC)
        return start < when <= end, False
    except (ValueError, TypeError, OverflowError):
        return False, False


def collect_entries(rows, cutoff, fetch, shared_cache=None):
    """Collect both providers' available observations, across all chosen towns."""
    start = cutoff - timedelta(hours=24)
    result = {}
    cache = shared_cache if shared_cache is not None else {}
    for row in rows:
        lat, lng, radius = round(row["lat"], 4), round(row["lng"], 4), row["dist_km"]
        key = (lat, lng, radius, cutoff)
        if key not in cache:
            cache[key] = fetch(lat, lng, radius, start, cutoff)
        local_zone = timezone_at(lat, lng)
        for obs in cache[key]:
            sid = str(obs.get("subId") or "")
            if not sid:
                continue
            eligible, date_only = observation_window_match(obs, local_zone, start, cutoff)
            if not eligible:
                continue
            entry = result.setdefault(sid, {"obs": obs, "towns": [], "date_only": date_only})
            if row["town"] not in entry["towns"]:
                entry["towns"].append(row["town"])
    return sorted(result.values(), key=lambda e: e["obs"].get("obsDt") or e["obs"].get("observed_at") or "", reverse=True)


def run_due(path, load_subscribers, fetch, build_payload, send_payload, now=None):
    """Send a recap at the first scheduler tick after each subscriber's 5 PM.

    The frozen batch and provider idempotency key survive restarts/retries.
    A day with zero available sightings is recorded, but sends no email.
    """
    now = now or datetime.now(UTC)
    accounts = defaultdict(list)
    snapshot = load_subscribers()
    for row in snapshot:
        if frequency_for(snapshot, row["email"]) == "daily":
            accounts[row["email"]].append(row)
    shared_cache = {}
    for email, rows in accounts.items():
        try:
            zone = subscriber_zone(rows)
            today = now.astimezone(zone).date().isoformat()
            cutoff = cutoff_for(now, zone)
            if now < cutoff:
                continue
            # Opting in after today's send time starts tomorrow, rather
            # than producing an unexpected off-schedule email.
            opted_in = rows[0].get("frequency_changed_at") or rows[0].get("subscribed_at")
            if opted_in:
                try:
                    changed = datetime.fromisoformat(opted_in.replace("Z", "+00:00"))
                    if changed.tzinfo is None:
                        changed = changed.replace(tzinfo=zone)
                    if changed > cutoff:
                        continue
                except (ValueError, TypeError):
                    pass
            with DATA_LOCK:
                state = read_json(path, {})
                account = state.get(email, {})
                # Keep the prior successful-send marker, so a subscriber
                # cannot get a second recap on the transition day.
                if account.get("last_sent") == today or account.get("last_checked") == today:
                    continue
                previously_sent_date_only = set(account.get("date_only_sent", [])) if account.get("last_sent") == (now.astimezone(zone).date() - timedelta(days=1)).isoformat() else set()
                batch = account.get("batch")
                if not batch or batch.get("version") != SCHEDULE_VERSION or batch.get("day") != today:
                    batch = None
            if not batch:
                entries = collect_entries(rows, cutoff, fetch, shared_cache)
                entries = [e for e in entries if not e["date_only"] or str(e["obs"]["subId"]) not in previously_sent_date_only]
                payload = build_payload(email, entries) if entries else None
                with DATA_LOCK:
                    state = read_json(path, {})
                    account = state.setdefault(email, {})
                    if frequency_for(load_subscribers(), email) != "daily":
                        continue
                    if account.get("last_sent") == today or account.get("last_checked") == today:
                        continue
                    if not entries:
                        account.update({"last_checked": today, "pending": {}})
                        account.pop("batch", None)
                        atomic_json(path, state)
                        print(f"Daily recap no sightings for {email} ({zone.key}), skipped email.", flush=True)
                        continue
                    key = hashlib.sha256(json.dumps([email, today, zone.key]).encode()).hexdigest()
                    batch = {"version": SCHEDULE_VERSION, "day": today, "key": "daily-local-" + key,
                             "count": len(entries), "payload": payload,
                             "date_only_sent": [str(e["obs"]["subId"]) for e in entries if e["date_only"]]}
                    account["batch"] = batch
                    account["pending"] = {}
                    atomic_json(path, state)
            if frequency_for(load_subscribers(), email) != "daily":
                continue
            result = send_payload(batch["payload"], batch["key"])
            if not result or not result.get("id"):
                continue
            with DATA_LOCK:
                state = read_json(path, {})
                account = state.get(email)
                if account and account.get("batch", {}).get("key") == batch["key"]:
                    account.update({"last_sent": today, "last_checked": today, "date_only_sent": batch.get("date_only_sent", [])})
                    account.pop("batch", None)
                    atomic_json(path, state)
            print(f"Daily recap emailed to {email}: {batch['count']} sighting(s), 5 PM {zone.key}. Resend id: {result['id']}", flush=True)
        except Exception as exc:
            # Source outages are retried, not misinterpreted as no sightings.
            print(f"Daily recap check failed for {email}: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)


def run_scheduler(run_once):
    """Independent of the slower individual-sighting scan."""
    while True:
        try:
            run_once()
        except Exception as exc:
            print(f"Daily recap scheduler failed: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        clock.sleep(30)
