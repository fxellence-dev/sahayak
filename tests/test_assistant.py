from datetime import datetime, timezone

import pytest

from mailagent import assistant, db as dbmod

NOW = datetime(2026, 12, 13, 10, 0)


@pytest.fixture
def s(tmp_path, monkeypatch):
    monkeypatch.setattr(dbmod, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(dbmod, "_local", type(dbmod._local)())  # fresh connection for the temp file
    return dbmod.get_settings()


def pending(item_id):
    return [r["fire_at"] for r in dbmod.db().execute(
        "SELECT fire_at FROM reminders WHERE item_id=? AND sent_at IS NULL ORDER BY fire_at", (item_id,))]


def test_bill_reminders_14_7_3_days_and_on_the_day(s):
    due = datetime(2027, 1, 5, 9, 0)
    item_id, times = assistant.add_item(s, "bill", "HSBC card", due, "£412.50", "monthly", now=NOW)
    assert pending(item_id) == ["2026-12-22T09:00", "2026-12-29T09:00", "2027-01-02T09:00", "2027-01-05T09:00"]
    # Added late: lead days already past are skipped, the day itself stays.
    item_id, _ = assistant.add_item(s, "bill", "Water", datetime(2026, 12, 15, 9, 0), now=NOW)
    assert pending(item_id) == ["2026-12-15T09:00"]
    # Own lead days per item.
    item_id, _ = assistant.add_item(s, "renewal", "Passport", datetime(2027, 3, 1, 9, 0), lead_days=[30], now=NOW)
    assert pending(item_id) == ["2027-01-30T09:00", "2027-03-01T09:00"]


def test_tick_sends_once_after_downtime_and_waits_when_slack_is_down(s):
    item_id, _ = assistant.add_item(s, "bill", "HSBC card", datetime(2027, 1, 5, 9, 0), now=NOW)
    later = datetime(2027, 1, 3, 12, 0)  # app was off: the 14-, 7- and 3-day reminders are all due
    assert assistant.tick(dbmod.get_settings(), lambda m: False, later) == 0
    assert len(pending(item_id)) == 4                       # Slack down: nothing marked, nothing lost
    sent = []
    assert assistant.tick(dbmod.get_settings(), lambda m: sent.append(m) or True, later) == 1
    assert len(sent) == 1 and "HSBC card" in sent[0]["text"] and "in 2 days" in sent[0]["text"]
    assert pending(item_id) == ["2027-01-05T09:00"]
    assert sent[0]["blocks"][1]["elements"][0]["action_id"] == "pa_done"


def test_done_moves_repeating_bill_to_next_month_and_closes_one_off(s):
    item_id, _ = assistant.add_item(s, "bill", "HSBC card", datetime(2027, 1, 31, 9, 0), recur="monthly", now=NOW)
    text = assistant.on_action("pa_done", str(item_id), now=NOW)
    assert "Marked paid" in text and "Sun 28 Feb" in text            # month-end clamps to 28 Feb
    assert assistant.get_item(item_id)["status"] == "active"
    one_off, _ = assistant.add_item(s, "reminder", "Call mum", datetime(2026, 12, 14, 18, 0), now=NOW)
    assistant.on_action("pa_done", str(one_off), now=NOW)
    assert assistant.get_item(one_off)["status"] == "done" and pending(one_off) == []
    assert "already" in assistant.on_action("pa_done", str(one_off), now=NOW)


def test_repeating_reminder_fires_then_rolls_on_and_past_appointment_closes(s):
    weekly, _ = assistant.add_item(s, "reminder", "Bins out", datetime(2026, 12, 14, 19, 0), recur="weekly", now=NOW)
    dentist, _ = assistant.add_item(s, "appointment", "Dentist", datetime(2026, 12, 15, 10, 30), now=NOW)
    assert pending(dentist) == ["2026-12-14T10:30", "2026-12-15T09:30"]
    sent = []
    assistant.tick(dbmod.get_settings(), lambda m: sent.append(m["text"]) or True, datetime(2026, 12, 14, 19, 0))
    assert any("Bins out" in t for t in sent)                         # sent before it rolls on
    assert assistant.get_item(weekly)["due"] == "2026-12-21T19:00" and pending(weekly) == ["2026-12-21T19:00"]
    assistant.tick(dbmod.get_settings(), lambda m: True, datetime(2026, 12, 15, 11, 0))
    assert assistant.get_item(dentist)["status"] == "done"


def test_snooze_and_undo_buttons(s):
    item_id, _ = assistant.add_item(s, "renewal", "Car insurance", datetime(2027, 3, 15, 9, 0), now=NOW)
    assert "Mon 14 Dec 09:00" in assistant.on_action("pa_snooze_tomorrow", str(item_id), now=NOW)
    assert "2026-12-14T09:00" in pending(item_id)
    assistant.on_action("pa_undo", str(item_id), now=NOW)
    assert assistant.get_item(item_id) is None and pending(item_id) == []


def test_route_normalizes_model_output(s, monkeypatch):
    out = '<think>x</think>{"intent": "add", "kind": "bill", "title": "HSBC", "due": "2027-01-05", ' \
          '"amount": "£412.50", "recur": "fortnightly", "lead_days": [3, "x", 14, 999], "days": "abc"}'
    monkeypatch.setattr(assistant.agent, "complete", lambda *a, **k: (out, 0))
    plan = assistant.route(s, "HSBC bill", now=NOW)
    assert (plan["intent"], plan["kind"], plan["recur"], plan["lead_days"], plan["days"]) == ("add", "bill", "", [14, 3], 7)
    monkeypatch.setattr(assistant.agent, "complete", lambda *a, **k: ("sorry, no idea", 0))
    assert assistant.route(s, "??", now=NOW)["intent"] == "help"


def test_list_reply_with_bill_total(s):
    assistant.add_item(s, "bill", "HSBC card", datetime(2026, 12, 20, 9, 0), "£412.50", now=NOW)
    assistant.add_item(s, "bill", "Council tax", datetime(2026, 12, 1, 9, 0), "£1,200", now=NOW)  # overdue
    assistant.add_item(s, "renewal", "Passport", datetime(2027, 6, 1, 9, 0), now=NOW)              # too far ahead
    plan = {"intent": "list", "days": 7, "kind": "", "query": ""}
    reply = assistant.respond(s, plan, "U1", None, NOW)
    text = str(reply["blocks"])
    assert "Council tax" in text and "overdue by 12 days" in text and "HSBC card" in text
    assert "Passport" not in text and "£1,612.50" in text
    reply = assistant.respond(s, {**plan, "days": 1, "kind": "renewal"}, "U1", None, NOW)
    assert "Nothing" in str(reply["blocks"]) and "Next after that" in str(reply["blocks"]) and "Passport" in str(reply["blocks"])


def test_card_numbers_are_never_stored():
    assert assistant.redact("my card is 4111 1111 1111 1234, exp 12/29") == "my card is •••• 1234, exp 12/29"
    assert assistant.redact("policy AV-123456") == "policy AV-123456"


def email_with(track, subject="Your statement"):
    eid = dbmod.db().execute("INSERT INTO emails(msgid, sender, subject, track, created) VALUES(?, ?, ?, ?, 'x')",
                             (f"<{subject}{track}>", "HSBC UK <alerts@hsbc.co.uk>", subject, track)).lastrowid
    return eid


def test_parse_track_cleans_model_output():
    from mailagent import agent
    assert agent.parse_track(None) is None and agent.parse_track({"kind": "offer", "provider": "X"}) is None
    assert agent.parse_track({"kind": "bill", "provider": "", "title": ""}) is None
    assert agent.parse_track({"kind": "bill", "title": "HSBC card", "due": "2027-01-05", "amount": None}) == \
        {"kind": "bill", "provider": "HSBC card", "title": "HSBC card", "due": "2027-01-05", "amount": ""}


def test_email_bill_is_suggested_then_tracked_updated_and_closed_by_payment(s):
    import json
    stmt = {"kind": "bill", "provider": "HSBC", "title": "HSBC credit card", "due": "2027-01-05", "amount": "£412.50"}
    email_with(json.dumps(stmt))
    posted = []
    assistant.tick(dbmod.get_settings(), lambda m: posted.append(m) or True, NOW)
    [card] = posted
    assert "Track this?" in card["text"] and "HSBC credit card" in card["text"]
    item = dbmod.db().execute("SELECT * FROM items").fetchone()
    assert item["status"] == "suggested" and pending(item["id"]) == []      # no reminders until confirmed
    assert "From your email" in str(card["blocks"][1])
    email_with(json.dumps(stmt), "Reminder: statement")                    # same statement again: ignored
    posted.clear(); assistant.tick(dbmod.get_settings(), lambda m: posted.append(m) or True, NOW)
    assert posted == []
    assert "Tracking" in assistant.on_action("pa_track_always", str(item["id"]), now=NOW)
    assert dbmod.get_settings()["track_always"] == ["hsbc"] and len(pending(item["id"])) == 4
    # Next month's statement updates the same item instead of adding another.
    email_with(json.dumps({**stmt, "due": "2027-02-05", "amount": "£99.00"}), "February statement")
    posted.clear(); assistant.tick(dbmod.get_settings(), lambda m: posted.append(m) or True, NOW)
    assert "Updated" in posted[0]["text"] and dbmod.db().execute("SELECT COUNT(*) FROM items").fetchone()[0] == 1
    assert assistant.get_item(item["id"])["amount"] == "£99.00"
    # Payment confirmation closes it.
    email_with(json.dumps({"kind": "paid", "provider": "hsbc", "title": "Payment received", "due": "", "amount": ""}), "Paid")
    posted.clear(); assistant.tick(dbmod.get_settings(), lambda m: posted.append(m) or True, NOW)
    assert "Marked paid" in posted[0]["text"] and assistant.get_item(item["id"])["status"] == "done"


def test_never_provider_and_stale_suggestions(s):
    import json
    bill = {"kind": "bill", "provider": "Temu", "title": "Temu", "due": "2026-12-20", "amount": "£5"}
    email_with(json.dumps(bill))
    posted = []
    assistant.tick(dbmod.get_settings(), lambda m: posted.append(m) or True, NOW)
    item_id = dbmod.db().execute("SELECT id FROM items").fetchone()[0]
    assert "won't suggest" in assistant.on_action("pa_never", str(item_id), now=NOW)
    assert dbmod.get_settings()["track_never"] == ["temu"] and assistant.get_item(item_id) is None
    email_with(json.dumps({**bill, "due": "2026-12-28"}), "again")
    posted.clear(); assistant.tick(dbmod.get_settings(), lambda m: posted.append(m) or True, NOW)
    assert posted == [] and dbmod.db().execute("SELECT COUNT(*) FROM items").fetchone()[0] == 0
    # A suggestion nobody answered disappears once its date has passed; past-dated emails are not suggested at all.
    assistant.add_item(s, "renewal", "Old", datetime(2026, 12, 14, 9, 0), now=NOW, status="suggested")
    email_with(json.dumps({**bill, "provider": "EDF", "due": "2026-12-01"}), "late")
    assistant.tick(dbmod.get_settings(), lambda m: True, datetime(2026, 12, 15, 9, 0))
    assert dbmod.db().execute("SELECT COUNT(*) FROM items").fetchone()[0] == 0


def test_appointments_sync_to_google_calendar_when_connected(s, monkeypatch):
    from mailagent import gcal
    calls = []

    def put_event(event_id, title, start, details):
        calls.append(("put", event_id, title, start))
        return event_id or f"ev{len(calls)}"
    monkeypatch.setattr(gcal, "can_write", lambda: True)
    monkeypatch.setattr(gcal, "put_event", put_event)
    monkeypatch.setattr(gcal, "delete_event", lambda event_id: calls.append(("delete", event_id)))

    bill, _ = assistant.add_item(s, "bill", "Card", datetime(2027, 1, 5, 9, 0), now=NOW)
    assert assistant.sync_cal(bill) == "" and calls == []                  # only appointments go in the calendar
    dentist, _ = assistant.add_item(s, "appointment", "Dentist", datetime(2026, 12, 15, 10, 30), now=NOW)
    assert "Added" in assistant.sync_cal(dentist) and assistant.get_item(dentist)["gcal_id"] == "ev1"
    assert "Moved" in assistant.sync_cal(dentist) and calls[-1][1] == "ev1"  # same event updated, not a second one
    assert assistant.cal_buttons(assistant.get_item(dentist)) == []         # no manual Add button once it's in
    assistant.on_action("pa_undo", str(dentist), now=NOW)
    assert calls[-1] == ("delete", "ev1")

    physio, _ = assistant.add_item(s, "appointment", "Physio", datetime(2026, 12, 14, 9, 0), recur="weekly", now=NOW)
    assistant.sync_cal(physio)
    assistant.tick(dbmod.get_settings(), lambda m: True, datetime(2026, 12, 14, 10, 0))
    assert calls[-1] == ("put", "", "Physio", datetime(2026, 12, 21, 9, 0))  # next week gets its own event

    monkeypatch.setattr(gcal, "put_event", lambda *a: (_ for _ in ()).throw(RuntimeError("Google said 403")))
    gp, _ = assistant.add_item(s, "appointment", "GP", datetime(2026, 12, 20, 9, 0), now=NOW)
    assert "Couldn't update Google Calendar: Google said 403" in assistant.sync_cal(gp)
    assert assistant.get_item(gp)["status"] == "active"                    # the item is kept either way


def test_calendar_read_through_google_sign_in(monkeypatch):
    from mailagent import gcal

    class Resp:
        status_code = 200

        def json(self):
            return {"items": [
                {"summary": "Dentist", "start": {"dateTime": "2026-12-15T10:30:00Z"}, "end": {"dateTime": "2026-12-15T11:00:00Z"}},
                {"summary": "Holiday", "start": {"date": "2026-12-15"}, "end": {"date": "2026-12-16"}},
                {"summary": "Gone", "status": "cancelled", "start": {"date": "2026-12-15"}}]}

    monkeypatch.setattr(gcal, "has_link", lambda: False)
    monkeypatch.setattr(gcal, "can_write", lambda: True)
    monkeypatch.setattr(gcal, "_api", lambda method, url, **kw: Resp())
    monkeypatch.setattr(gcal, "_cache", {"url": None, "at": 0.0, "cal": None})
    evs, err = gcal.between(datetime(2026, 12, 15), datetime(2026, 12, 16))
    assert err == "" and gcal.connected()
    assert [(e["title"], e["all_day"]) for e in evs] == [("Holiday", True), ("Dentist", False)]  # all-day first
    assert evs[1]["start"] == datetime(2026, 12, 15, 10, 30).replace(tzinfo=timezone.utc).astimezone().replace(tzinfo=None)
