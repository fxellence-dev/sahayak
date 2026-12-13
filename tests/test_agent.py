import json
from datetime import datetime

import pytest

from mailagent import agent

RAW = b"""From: Jane Doe <jane@example.com>
Subject: Budget review
Date: Mon, 7 Dec 2026 09:00:00 +0000
Message-ID: <abc@example.com>
MIME-Version: 1.0
Content-Type: multipart/alternative; boundary="b"

--b
Content-Type: text/html; charset=utf-8

<html><head><style>p{color:red}</style></head><body><p>Please send the &amp; numbers</p><script>x()</script></body></html>
--b--
"""


def test_parse_message_html_only():
    m = agent.parse_message(7, RAW)
    assert m["msgid"] == "<abc@example.com>"
    assert m["subject"] == "Budget review"
    assert m["body"] == "Please send the & numbers"


def test_parse_result_handles_thinking_fences_and_bad_values():
    text = '<think>{"nope": 1}</think>```json\n{"priority": "9", "summary": " hi ", "actions": ["a", ""], "replies": "x"}\n```'
    r = agent.parse_result(text)
    assert r == {"priority": 5, "category": "urgent", "summary": "hi", "actions": ["a"], "replies": [], "track": None}
    with pytest.raises(ValueError):
        agent.parse_result("no json here")


def blocks_text(blocks):
    """All visible text of a Block Kit layout, in order."""
    out = []
    for b in blocks:
        if "text" in b:
            out.append(b["text"]["text"])
        out += [e["text"] for e in b.get("elements", [])]
    return "\n".join(out)


def row(**kw):
    base = {"priority": 3, "category": "info", "subject": "S", "sender": "Ann <ann@x.com>", "summary": "sum",
            "actions": "[]", "replies": "[]", "error": None, "received": "Mon, 7 Dec 2026 08:16:00 +0000",
            "created": "2026-12-07T08:16:30", "account": "a1", "msgid": "<id1@x.com>"}
    return {**base, **kw}


GMAIL = {"a1": {"imap_host": "imap.gmail.com", "imap_user": "me@gmail.com"}}


def test_slack_alert_card_is_escaped_and_complete():
    assert agent.slack_escape("<!channel> a&b <http://x|y>") == "&lt;!channel&gt; a&amp;b &lt;http://x|y&gt;"
    e = row(priority=5, category="urgent", subject="<!here> pay now", actions=json.dumps(["do it"]),
            replies=json.dumps(["ok\nthanks"]))
    text = blocks_text(agent.alert_blocks(e, GMAIL))
    assert "<!here>" not in text and "&lt;!here&gt; pay now" in text
    assert "URGENT" in text and "☐  do it" in text and "> ok\n> thanks" in text
    assert "mail.google.com/mail/u/me%40gmail.com/#search/rfc822msgid%3Aid1%40x.com|Open in Gmail" in text
    assert "📥 me@gmail.com" in text


def test_digest_layout_order_and_promo_by_sender():
    rows = [row(category="info", subject="Weekly report"),
            row(category="promo", priority=1, subject="Sale 1", sender="Temu <a@temu.com>"),
            row(category="promo", priority=1, subject="Sale 2", sender="Temu <b@temu.com>"),
            row(category="action", subject="Sign form", actions=json.dumps(["Sign by Friday"]))]
    blocks = agent.digest_blocks(rows, GMAIL, now=datetime(2026, 12, 7, 8, 0))
    text = blocks_text(blocks)
    assert blocks[0]["text"]["text"] == "🗞️ Morning digest · Mon 07 Dec"
    assert text.index("Take action") < text.index("Information") < text.index("Promotional")
    assert "☐  Sign by Friday" in text and "From Temu (2)." in text and "Sale 1" not in text


def test_long_digest_splits_within_slack_limits(monkeypatch):
    sent = []
    monkeypatch.setattr(agent, "slack_post", lambda text, url=None, blocks=None: sent.append(blocks))
    rows = [row(category="action", subject=f"Task {i}", summary="x" * 500) for i in range(12)] + \
           [row(category="info", subject=f"News {i}", summary="y" * 300) for i in range(60)]
    agent.post_blocks("t", agent.digest_blocks(rows, {}))
    assert len(sent) >= 1 and all(len(b) <= 50 for b in sent)
    assert all(len(x["text"]["text"]) <= 3000 for b in sent for x in b if "text" in x)


def test_digest_schedule():
    times = agent.parse_times("08:00, 18:30")
    assert times == [(8, 0), (18, 30)]
    now = datetime(2026, 12, 7, 9, 0)
    assert agent.due_digest(times, "", now)                      # never sent, 08:00 passed
    assert not agent.due_digest(times, "2026-12-07T08:01:00", now)  # already sent after 08:00
    assert agent.due_digest(times, "2026-12-06T19:00:00", now)   # last one yesterday
    assert not agent.due_digest(times, "2026-12-06T19:00:00", datetime(2026, 12, 7, 7, 0))
    for bad in ("8", "25:00", "aa:bb"):
        with pytest.raises(ValueError):
            agent.parse_times(bad)


def test_match_rules():
    m = {"sender": "Boss <CEO@acme.com>", "subject": "Payroll", "body": "see invoice"}
    rules = [
        {"name": "vip", "field": "from", "contains": "ceo@acme.com", "action": "alert"},
        {"name": "inv", "field": "subject", "contains": "invoice", "action": "skip"},   # only in body, so no match
        {"name": "any", "field": "any", "contains": " , INVOICE", "action": "local"},
        {"name": "off", "field": "any", "contains": "payroll", "action": "skip", "enabled": False},
    ]
    assert [r["name"] for r in agent.match_rules(rules, m)] == ["vip", "any"]


def test_email_type_from_model_or_fallback():
    assert agent.parse_result('{"type": "Promo", "priority": 4}')["category"] == "promo"
    assert agent.parse_result('{"priority": 5}')["category"] == "urgent"
    assert agent.parse_result('{"priority": 3, "actions": ["pay bill"]}')["category"] == "action"
    assert agent.parse_result('{"type": "weird", "priority": 1}')["category"] == "promo"
    old_row = {"category": "work", "priority": 2, "actions": "[]"}   # rows from before types existed
    assert agent.email_type(old_row) == "info"


def test_single_account_settings_migrate_once(tmp_path, monkeypatch):
    from mailagent import db
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(db, "_local", type(db._local)())          # fresh connection for the temp file
    secrets = {"imap_password": "pw"}
    monkeypatch.setattr(db, "get_secret", lambda k: secrets.get(k, ""))
    monkeypatch.setattr(db, "set_secret", lambda k, v: secrets.__setitem__(k, v))
    for k, v in {"imap_host": "imap.gmail.com", "imap_user": "me@gmail.com", "_last_uid": 42, "_uidvalidity": 7}.items():
        db.set_setting(k, v)
    db.db().execute("INSERT INTO emails(msgid, created) VALUES('<old>', 'x')")
    [acct] = db.get_settings()["accounts"]
    assert (acct["imap_user"], acct["_last_uid"], acct["_uidvalidity"]) == ("me@gmail.com", 42, 7)
    assert secrets[f"imap_password:{acct['id']}"] == "pw"
    assert db.db().execute("SELECT account FROM emails").fetchone()[0] == acct["id"]
    db.set_setting("accounts", [])                               # user removes it later
    assert db.get_settings()["accounts"] == []                   # it does not come back


def test_narada_search_terms_and_users():
    from mailagent import narada
    assert narada.imap_term('HSBC "bank"\\') == '"HSBC bank"'
    assert narada.imap_term("  ") == ""
    assert narada.allowed_users({"narada_users": "u01ABCDEF, W02XYZ123"}) == {"U01ABCDEF", "W02XYZ123"}


def test_narada_slack_format():
    from mailagent import narada
    assert narada.slack_format("*   **Sender:** HSBC <x@hsbc.com>\n    - note") == "• *Sender:* HSBC &lt;x@hsbc.com&gt;\n    • note"


def test_next_digest():
    times = agent.parse_times("08:00,18:00")
    assert agent.next_digest(times, datetime(2026, 12, 7, 9, 0)) == datetime(2026, 12, 7, 18, 0)
    assert agent.next_digest(times, datetime(2026, 12, 7, 19, 0)) == datetime(2026, 12, 8, 8, 0)
    assert agent.next_digest([], datetime(2026, 12, 7, 9, 0)) is None


def test_rules_match_whole_words_only():
    rule = [{"name": "bank", "field": "any", "contains": "SBI, ICICI, @bank.com", "action": "alert"}]
    def hit(sender="", subject="", body=""):
        return bool(agent.match_rules(rule, {"sender": sender, "subject": subject, "body": body}))
    assert hit(body="Your SBI statement")
    assert hit(sender="Alerts <alerts@bank.com>")
    assert not hit(body="Celebrate lesbian visibility week")      # 'sbi' inside a word
    assert not hit(body="ICICIX promo")


def test_scheduler_sends_digest_and_bundle_when_enabled(monkeypatch):
    calls = []
    monkeypatch.setattr(agent, "run_once", lambda trigger: calls.append("check"))
    monkeypatch.setattr(agent, "send_digest", lambda: calls.append("digest"))
    monkeypatch.setattr(agent, "send_alert_bundle", lambda: calls.append("bundle"))
    monkeypatch.setattr(agent, "set_setting", lambda k, v: None)
    monkeypatch.setattr(agent, "db", lambda: type("D", (), {"execute": lambda self, *a: type("R", (), {"fetchone": lambda self: (1,)})()})())
    s = {"enabled": True, "interval_min": 120, "alert_mode": "bundled", "alert_batch_min": 120,
         "digest_times": "08:00,22:00", "brief_time": "", "_last_digest": "2026-12-06T20:30:00", "_last_bundle": "2026-12-07T07:00:00"}
    now = datetime(2026, 12, 7, 9, 0).timestamp()          # 08:00 digest is due; bundle last went 2 h ago
    agent.scheduler_tick(s, {"last_run": now - 60}, now)
    assert calls == ["bundle", "digest"]
    calls.clear()
    agent.scheduler_tick({**s, "enabled": False}, {"last_run": 0}, now)
    assert calls == []


def test_narada_watchdog_restarts_on_error_storm(monkeypatch):
    import time as _time
    from mailagent import narada
    calls, ticks = [], iter([None, None, StopIteration])

    def fake_sleep(_):
        t = next(ticks)
        if t:
            raise t()
    monkeypatch.setattr(narada.time, "sleep", fake_sleep)
    monkeypatch.setattr(narada, "start", lambda: (calls.append(1), narada._socket_errors.clear()))
    monkeypatch.setitem(narada.status, "state", "connected")
    narada._socket_errors[:] = [_time.time()] * 5   # tick 1: error storm -> restart
    try:
        narada.watchdog()
    except StopIteration:
        pass
    assert calls == [1]
    narada._socket_errors[:] = [_time.time()] * 2   # a couple of errors: no restart
    ticks = iter([None, StopIteration])
    try:
        narada.watchdog()
    except StopIteration:
        pass
    assert calls == [1]


def test_morning_brief_takes_over_its_digest_slot():
    assert agent.digest_slots({"digest_times": "08:00,12:00,8:00,21:00", "brief_time": "08:00"}) == [(12, 0), (21, 0)]
    assert agent.digest_slots({"digest_times": "08:00", "brief_time": ""}) == [(8, 0)]
