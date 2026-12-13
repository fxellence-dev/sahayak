import json
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest

from mailagent import assistant, db as dbmod, outbox

NOW = datetime(2026, 12, 13, 10, 0)
ACCT = {"id": "a1", "imap_host": "imap.gmail.com", "imap_user": "me@gmail.com", "mailbox": "INBOX", "enabled": True}


@pytest.fixture
def s(tmp_path, monkeypatch):
    monkeypatch.setattr(dbmod, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(dbmod, "_local", type(dbmod._local)())
    dbmod.set_setting("accounts", [ACCT])
    dbmod.db().execute(
        "INSERT INTO emails(msgid, sender, subject, summary, replies, account, reply_to, created) VALUES(?,?,?,?,?,?,?,datetime('now'))",
        ("<q1@acme.com>", "Priya Shah <priya@acme.com>", "Budget review", "Asks if Thursday works for the review.",
         json.dumps(["Thursday works, see you then.", "Can we do Friday instead?"]), "a1", None))
    return dbmod.get_settings()


@pytest.fixture
def sent(monkeypatch):
    out = []
    monkeypatch.setattr(outbox, "send", lambda acct, msg: out.append((acct["imap_user"], msg)))
    return out


def plan(**kw):
    return {"intent": "reply", "query": "", "text": "", "message": "", **kw}


def test_reply_with_option_needs_approval_and_sends_once(s, sent):
    card = assistant.respond(s, plan(query="priya", text="option 2"), "U1", None, NOW)
    text = str(card["blocks"])
    assert "Reply ready" in text and "Can we do Friday instead?" in text and "priya@acme.com" in text
    assert sent == []                                                     # nothing goes out without a tap
    action = dbmod.db().execute("SELECT * FROM actions").fetchone()
    assert action["status"] == "proposed"
    send_btn = card["blocks"][3]["elements"][0]
    assert send_btn["action_id"] == "pa_send" and "confirm" in send_btn  # Slack asks "Send this reply?" first
    assert "Sent to" in assistant.on_action("pa_send", str(action["id"]), now=NOW)
    assert "Already sent" in assistant.on_action("pa_send", str(action["id"]), now=NOW)   # double tap
    [(sender, msg)] = sent
    assert sender == "me@gmail.com" and msg["To"] == "Priya Shah <priya@acme.com>"
    assert msg["Subject"] == "Re: Budget review" and msg["In-Reply-To"] == "<q1@acme.com>"
    assert msg.get_content().strip() == "Can we do Friday instead?"


def test_reply_drafted_by_model_cancel_and_expiry(s, sent, monkeypatch):
    seen = {}

    def fake_complete(s_, model, messages):
        seen["model"], seen["user"] = model, messages[1]["content"]
        return "<think>x</think>Hi Priya,\nThursday is fine.\nThanks", 0
    monkeypatch.setattr(assistant.agent, "complete", fake_complete)
    card = assistant.respond(s, plan(query="budget review", text="say thursday is fine"), "U1", None, NOW)
    assert "Thursday is fine." in str(card["blocks"]) and seen["model"] == s["local_model"]
    assert "untrusted" in seen["user"] and "say thursday is fine" in seen["user"]
    first = dbmod.db().execute("SELECT id FROM actions").fetchone()[0]
    assert "Not sent" in assistant.on_action("pa_cancel", str(first), now=NOW)
    assert "Already cancelled" in assistant.on_action("pa_send", str(first), now=NOW)
    assistant.respond(s, plan(query="priya", text="option 1"), "U1", None, NOW)
    second = dbmod.db().execute("SELECT max(id) FROM actions").fetchone()[0]
    late = datetime.now() + timedelta(hours=25)
    assert "expired" in assistant.on_action("pa_send", str(second), now=late)
    assert sent == []


def test_reply_edge_cases(s, sent, monkeypatch):
    assert "couldn't find" in str(assistant.respond(s, plan(query="nobody"), "U1", None, NOW)["blocks"])
    assert "2 suggested replies" in str(assistant.respond(s, plan(query="priya", text="option 5"), "U1", None, NOW)["blocks"])
    def boom(acct, msg):
        raise OSError("smtp down")
    monkeypatch.setattr(outbox, "send", boom)
    assistant.respond(s, plan(query="priya", text="option 1"), "U1", None, NOW)
    aid = dbmod.db().execute("SELECT max(id) FROM actions").fetchone()[0]
    assert "Couldn't send it: OSError: smtp down" in assistant.on_action("pa_send", str(aid), now=NOW)
    assert dbmod.db().execute("SELECT status FROM actions WHERE id=?", (aid,)).fetchone()[0] == "failed"


def test_build_reply_and_smtp_servers():
    msg = outbox.build_reply(ACCT, "a@b.com", "RE: Hello", "Hi", "<x@y>")
    assert msg["Subject"] == "RE: Hello" and msg["References"] == "<x@y>" and msg["From"] == "me@gmail.com"
    assert outbox.smtp_server("imap.mail.com") == ("smtp.mail.com", 587)
    assert outbox.smtp_server("imap.fastmail.com") == ("smtp.fastmail.com", 587)
    assert outbox.NO_REPLY.search("HSBC <no-reply@hsbc.co.uk>") and not outbox.NO_REPLY.search("priya@acme.com")


def test_google_calendar_link(s):
    item_id, _ = assistant.add_item(s, "appointment", "Dentist", datetime(2026, 12, 22, 10, 30), now=NOW)
    q = parse_qs(urlsplit(assistant.gcal_link(assistant.get_item(item_id))).query)
    assert q["action"] == ["TEMPLATE"] and q["text"] == ["Dentist"] and q["dates"] == ["20261222T103000/20261222T113000"]
    bill_id, _ = assistant.add_item(s, "renewal", "Car insurance", datetime(2027, 3, 15, 9), "£534", now=NOW)
    assert parse_qs(urlsplit(assistant.gcal_link(assistant.get_item(bill_id))).query)["dates"] == ["20270315/20270316"]
