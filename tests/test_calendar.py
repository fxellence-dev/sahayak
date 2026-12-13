from datetime import datetime, timedelta

import icalendar
import pytest

from mailagent import assistant, db as dbmod, gcal

# Google-style feed: a weekly standup (one week skipped, one moved), an all-day event, a cancelled one,
# and a meeting set in New York time.
ICS = b"""BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Google Inc//Google Calendar 70.9054//EN
BEGIN:VEVENT
UID:standup
DTSTART;TZID=Europe/London:20261207T093000
DTEND;TZID=Europe/London:20261207T094500
RRULE:FREQ=WEEKLY;BYDAY=MO
EXDATE;TZID=Europe/London:20261221T093000
SUMMARY:Standup
LOCATION:Zoom
END:VEVENT
BEGIN:VEVENT
UID:standup
RECURRENCE-ID;TZID=Europe/London:20261214T093000
DTSTART;TZID=Europe/London:20261214T110000
DTEND;TZID=Europe/London:20261214T111500
SUMMARY:Standup (moved)
END:VEVENT
BEGIN:VEVENT
UID:holiday
DTSTART;VALUE=DATE:20261214
DTEND;VALUE=DATE:20261215
SUMMARY:Office closed
END:VEVENT
BEGIN:VEVENT
UID:cancelled
DTSTART;TZID=Europe/London:20261214T150000
DTEND;TZID=Europe/London:20261214T160000
STATUS:CANCELLED
SUMMARY:Old meeting
END:VEVENT
BEGIN:VEVENT
UID:ny
DTSTART;TZID=America/New_York:20261215T090000
DTEND;TZID=America/New_York:20261215T100000
SUMMARY:Call with NY team
END:VEVENT
END:VCALENDAR
"""
CAL = icalendar.Calendar.from_ical(ICS)
NOW = datetime(2026, 12, 14, 7, 55)  # Monday morning


@pytest.fixture
def s(tmp_path, monkeypatch):
    monkeypatch.setattr(dbmod, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(dbmod, "_local", type(dbmod._local)())
    return dbmod.get_settings()


def london(monkeypatch):
    """Runs the test in London time; the time zone is put back afterwards."""
    import time
    monkeypatch.setenv("TZ", "Europe/London")
    time.tzset()


@pytest.fixture(autouse=True)
def restore_tz():
    import time
    yield
    time.tzset()  # monkeypatch has restored TZ by now


def test_events_expand_repeats_exceptions_and_time_zones(monkeypatch):
    london(monkeypatch)
    start = datetime(2026, 12, 14)
    evs = gcal.events(CAL, start, start + timedelta(days=15))
    got = [(e["start"].strftime("%a %d %H:%M"), e["title"], e["all_day"]) for e in evs]
    assert got == [
        ("Mon 14 00:00", "Office closed", True),        # all-day first
        ("Mon 14 11:00", "Standup (moved)", False),     # moved occurrence replaces 09:30; cancelled one dropped
        ("Tue 15 14:00", "Call with NY team", False),   # 09:00 New York = 14:00 London
        ("Mon 28 09:30", "Standup", False),             # 21 Dec skipped by EXDATE
    ]


def test_check_url():
    assert gcal.check_url("https://calendar.google.com/calendar/ical/me%40gmail.com/private-abc/basic.ics") == ""
    assert "https" in gcal.check_url("http://example.com/a.ics")
    assert ".ics" in gcal.check_url("https://calendar.google.com/calendar/u/0/r")


def test_calendar_reply_groups_by_day(monkeypatch):
    london(monkeypatch)
    start = datetime(2026, 12, 14)
    evs = gcal.events(CAL, start, start + timedelta(days=2))
    text = assistant.calendar_text(evs, start, 2, NOW)
    assert text.startswith(":calendar: *Mon 14 Dec* · today\n• All day: *Office closed*\n• 11:00–11:15 *Standup (moved)*")
    assert "*Tue 15 Dec* · tomorrow\n• 14:00–15:00 *Call with NY team*" in text
    assert "Nothing on your calendar" in assistant.calendar_text([], start, 1, NOW)


def test_brief_has_calendar_overdue_and_week_with_buttons(s, monkeypatch):
    london(monkeypatch)
    assistant.add_item(s, "bill", "Council tax", datetime(2026, 12, 1, 9), "£1,200", now=NOW - timedelta(days=20))
    assistant.add_item(s, "bill", "HSBC card", datetime(2026, 12, 18, 9), "£412.50", now=NOW)
    assistant.add_item(s, "renewal", "Passport", datetime(2027, 6, 1, 9), now=NOW)          # too far ahead
    evs = gcal.events(CAL, datetime(2026, 12, 14), datetime(2026, 12, 15))
    msg = assistant.brief_message(NOW, evs, "", True, 3)
    text = str(msg["blocks"])
    assert "Good morning · Monday 14 Dec" in text and "2 events today" in text and "1 overdue" in text
    assert "3 new emails" in text and "Standup (moved)" in text and "Council tax" in text and "HSBC card" in text
    assert "Passport" not in text
    assert sum(b.get("accessory", {}).get("action_id") == "pa_done" for b in msg["blocks"]) == 2
    broken = str(assistant.brief_message(NOW, [], "ConnectError: offline", True, 0)["blocks"])
    assert "couldn't read your calendar" in broken
    assert "connect Google Calendar" in str(assistant.brief_message(NOW, [], "", False, 0)["blocks"])


def test_brief_timing_and_retry(s, monkeypatch):
    s = {**s, "brief_time": "08:00", "_last_brief": "2026-12-13T08:00:05"}
    assert assistant.brief_slot(s, datetime(2026, 12, 14, 7, 59)) is None
    assert assistant.brief_slot(s, datetime(2026, 12, 14, 8, 0)) == datetime(2026, 12, 14, 8, 0)
    assert assistant.brief_slot(s, datetime(2026, 12, 14, 12, 30)) is None             # Mac was off all morning
    assert assistant.brief_slot({**s, "_last_brief": "2026-12-14T08:00:30"}, datetime(2026, 12, 14, 9)) is None
    assert assistant.brief_slot({**s, "brief_time": ""}, datetime(2026, 12, 14, 8)) is None
    monkeypatch.setattr(gcal, "connected", lambda: False)
    monkeypatch.setattr(assistant, "_brief_retry_at", [0.0])
    dbmod.db().execute("INSERT INTO emails(msgid, subject, sender, priority, category, created) "
                       "VALUES('<1>', 'Hello', 'a@b.c', 3, 'info', 'x')")
    t = datetime(2026, 12, 14, 8, 0, 10)
    assistant.brief_tick(s, lambda m: False, t)                                         # Slack down
    assert dbmod.get_settings()["_last_brief"] == "" and assistant._brief_retry_at[0] > t.timestamp()
    sent = []
    assistant.brief_tick(s, lambda m: sent.append(m) or True, t + timedelta(minutes=1))  # still waiting
    assert sent == []
    assistant.brief_tick(s, lambda m: sent.append(m) or True, t + timedelta(minutes=6))
    assert len(sent) == 2 and "Hello" in str(sent[1]["blocks"])                         # brief, then the digest
    assert dbmod.db().execute("SELECT digested FROM emails").fetchone()[0] == 1
    assert dbmod.get_settings()["_last_brief"].startswith("2026-12-14T08:06")
