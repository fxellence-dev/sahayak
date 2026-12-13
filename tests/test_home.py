"""Home page: one summary of email, reminders and money; the email dashboard now lives at /email."""
from datetime import datetime, timedelta

from fastapi.testclient import TestClient

from mailagent import assistant, web
from mailagent.db import set_setting
from test_money import add_statement, s  # noqa: F401  (s is the temporary-database fixture)


def test_home_and_email_pages(s, monkeypatch):  # noqa: F811
    now = datetime.now()
    assistant.add_item(s, "bill", "Council tax", now - timedelta(days=2), "£180", now=now)
    assistant.add_item(s, "appointment", "Dentist", now + timedelta(days=3), now=now)
    add_statement("Tesco Clubcard card ••5583", "card", (now - timedelta(days=60)).date().isoformat(), [],
                  {"bank": "Tesco Bank", "balance": 1204.18, "debit": 25.0, "due": (now + timedelta(days=2)).date().isoformat()})
    set_setting("money_review", {"at": "2026-12-13T14:00", "model": "ollama_chat/qwen", "summary": "Pay the cards.",
                                 "statements": 1, "insights": [{"severity": "high", "title": "Card interest",
                                                                "detail": "£968 stays on Tesco.", "saving": 219.0, "action": None}]})
    monkeypatch.setattr(web.gcal, "connected", lambda: False)
    c = TestClient(web.app, base_url="http://localhost")

    home = c.get("/").text
    assert "1 reminder overdue" in home and "Council tax" in home and "Dentist" in home
    assert "Tesco Clubcard card ••5583 payment" in home and "£25.00 by Direct Debit" in home
    assert "Card interest" in home and "save about £219.00 a year" in home
    assert "Time for new statements" in home  # the latest Tesco statement is 60 days old

    email = c.get("/email")
    assert email.status_code == 200 and "<h1>Email</h1>" in email.text
