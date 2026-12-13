"""Google Calendar. Reading uses the calendar's secret iCal address, or Google sign-in when there is no address.
Writing (adding Narada's appointments) is optional and uses Google sign-in (OAuth) limited to events.
The address and the sign-in token are passwords, so they live in the Keychain."""
import time
from datetime import date, datetime, timedelta
from urllib.parse import quote, urlencode

import httpx
import icalendar
import recurring_ical_events

from .db import delete_secret, get_secret, set_secret

SECRET = "calendar_ics_url"
CACHE_SEC = 15 * 60  # Google refreshes the feed every few hours anyway
_cache = {"url": None, "at": 0.0, "cal": None}


def check_url(url):
    """'' if usable, else what is wrong with it."""
    if not url.startswith("https://"):
        return "Paste the full address; it starts with https://"
    if not url.split("?")[0].endswith(".ics"):
        return "That is not an iCal address: it should end in .ics (Google: “Secret address in iCal format”)"
    return ""


def load(url=None, force=False):
    """The parsed calendar, cached for 15 minutes; None when no calendar is connected."""
    url = url or get_secret(SECRET)
    if not url:
        return None
    if not force and _cache["url"] == url and time.time() - _cache["at"] < CACHE_SEC:
        return _cache["cal"]
    resp = httpx.get(url, timeout=20, follow_redirects=True)
    resp.raise_for_status()
    cal = icalendar.Calendar.from_ical(resp.content)
    _cache.update(url=url, at=time.time(), cal=cal)
    return cal


def _local(value):
    """iCal date or datetime -> (naive local datetime, all_day)."""
    if isinstance(value, datetime):
        return (value.astimezone().replace(tzinfo=None) if value.tzinfo else value), False
    return datetime.combine(value, datetime.min.time()), True


def events(cal, start, end):
    """Events overlapping [start, end) (naive local datetimes), in order; all-day ones first on each day.
    Repeating events, moved occurrences and time zones are handled by recurring_ical_events."""
    out = []
    for ev in recurring_ical_events.of(cal).between(start.astimezone(), end.astimezone()):
        if str(ev.get("STATUS", "")).upper() == "CANCELLED":
            continue
        first, all_day = _local(ev["DTSTART"].dt)
        if ev.get("DTEND"):
            last, _ = _local(ev["DTEND"].dt)
        elif ev.get("DURATION"):
            last = first + ev["DURATION"].dt
        else:
            last = first + timedelta(days=1) if all_day else first
        out.append({"start": first, "end": last, "all_day": all_day,
                    "title": str(ev.get("SUMMARY") or "(no title)").strip(),
                    "location": str(ev.get("LOCATION") or "").strip()})
    return sorted(out, key=lambda e: (e["start"].date(), not e["all_day"], e["start"]))


def between(start, end):
    """(events, error text). Never raises: a calendar problem must not stop a brief or a reply.
    Reads the secret iCal address when there is one, else the events through Google sign-in."""
    try:
        if has_link():
            return events(load(), start, end), ""
        return (api_events(start, end) if can_write() else []), ""
    except Exception as e:
        return [], f"{type(e).__name__}: {e}"


def api_events(start, end):
    """Events in [start, end) through Google sign-in (its events scope can read them too), as events() gives them."""
    key = ("api", start, end)
    if _cache["url"] == key and time.time() - _cache["at"] < 5 * 60:  # shortcut: one window cached; Home and the brief ask the same
        return _cache["cal"]
    out, page = [], None
    while True:
        resp = _api("GET", EVENTS, params={"timeMin": start.astimezone().isoformat(), "timeMax": end.astimezone().isoformat(),
                                           "singleEvents": "true", "orderBy": "startTime", "maxResults": 250,
                                           **({"pageToken": page} if page else {})})
        if resp.status_code != 200:
            raise _google_error(resp)
        body = resp.json()
        for ev in body.get("items", []):
            if ev.get("status") == "cancelled":
                continue
            all_day = "date" in ev.get("start", {})
            when = lambda x: datetime.fromisoformat(x["date"]) if all_day else \
                datetime.fromisoformat(x["dateTime"]).astimezone().replace(tzinfo=None)
            out.append({"start": when(ev["start"]), "end": when(ev.get("end", ev["start"])), "all_day": all_day,
                        "title": (ev.get("summary") or "(no title)").strip(), "location": (ev.get("location") or "").strip()})
        page = body.get("nextPageToken")
        if not page:
            break
    out.sort(key=lambda e: (e["start"].date(), not e["all_day"], e["start"]))
    _cache.update(url=key, at=time.time(), cal=out)
    return out


def day_start(d):
    return datetime.combine(d if isinstance(d, date) else d.date(), datetime.min.time())


def has_link():
    return bool(get_secret(SECRET))


def connected():
    """The calendar can be read: by its secret iCal address, or through Google sign-in."""
    return has_link() or can_write()


# ---------- write access: Google sign-in, events only ----------

SCOPE = "https://www.googleapis.com/auth/calendar.events"  # create/change events; no calendar settings or sharing
CLIENT_ID, CLIENT_SECRET, REFRESH = "google_client_id", "google_client_secret", "google_refresh_token"
TOKEN_URL = "https://oauth2.googleapis.com/token"
EVENTS = "https://www.googleapis.com/calendar/v3/calendars/primary/events"
_token = {"value": "", "until": 0.0}


def can_write():
    return bool(get_secret(REFRESH))


def auth_url(redirect_uri, state):
    return "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
        "client_id": get_secret(CLIENT_ID), "redirect_uri": redirect_uri, "response_type": "code", "scope": SCOPE,
        "access_type": "offline", "prompt": "consent", "state": state})  # offline + consent: always a refresh token


def _google_error(resp):
    try:
        body = resp.json()
        err = body.get("error")
        msg = err.get("message") if isinstance(err, dict) else body.get("error_description") or err
    except ValueError:
        msg = resp.text[:200]
    return RuntimeError(f"Google said {resp.status_code}: {msg}")


def _token_call(**data):
    resp = httpx.post(TOKEN_URL, timeout=20, data={
        "client_id": get_secret(CLIENT_ID), "client_secret": get_secret(CLIENT_SECRET), **data})
    if resp.status_code != 200:
        if "invalid_grant" in resp.text and data.get("grant_type") == "refresh_token":
            raise RuntimeError("Google sign-in expired or was revoked: reconnect on the Assistant page")
        raise _google_error(resp)
    body = resp.json()
    _token.update(value=body["access_token"], until=time.time() + body.get("expires_in", 3600) - 60)
    return body


def finish_auth(code, redirect_uri):
    """Swaps the code Google sent back for a long-lived refresh token."""
    body = _token_call(code=code, grant_type="authorization_code", redirect_uri=redirect_uri)
    if not body.get("refresh_token"):
        raise RuntimeError("Google sent no refresh token. Remove the app at myaccount.google.com/permissions "
                           "and connect again.")
    set_secret(REFRESH, body["refresh_token"])


def _api(method, url, **kw):
    if time.time() >= _token["until"]:
        _token_call(refresh_token=get_secret(REFRESH), grant_type="refresh_token")
    return httpx.request(method, url, headers={"Authorization": f"Bearer {_token['value']}"}, timeout=20, **kw)


def put_event(event_id, title, start, details):
    """Creates a one-hour event at `start` (naive local time), or moves/renames event_id. Returns the event id."""
    body = {"summary": title, "description": details,
            "start": {"dateTime": start.astimezone().isoformat()},
            "end": {"dateTime": (start + timedelta(hours=1)).astimezone().isoformat()}}
    resp = _api("PATCH", f"{EVENTS}/{quote(event_id)}", json=body) if event_id else _api("POST", EVENTS, json=body)
    if resp.status_code != 200:
        raise _google_error(resp)
    return resp.json()["id"]


def delete_event(event_id):
    resp = _api("DELETE", f"{EVENTS}/{quote(event_id)}")
    if resp.status_code not in (200, 204, 404, 410):  # 404/410: already gone
        raise _google_error(resp)


def disconnect():
    token = get_secret(REFRESH)
    if token:
        try:  # also revoke at Google; removing it here is what matters
            httpx.post("https://oauth2.googleapis.com/revoke", data={"token": token}, timeout=10)
        except httpx.HTTPError:
            pass
    delete_secret(REFRESH)
    _token.update(value="", until=0.0)
