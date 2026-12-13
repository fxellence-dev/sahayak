"""AI review: anomalies found in code, and the model's insights checked before they are stored."""
import json

from mailagent import ask, review
from mailagent.db import get_settings
from test_money import NOW, add_statement, monthly, s  # noqa: F401  (s is the temporary-database fixture)


def test_anomalies_and_stored_review(s, monkeypatch):  # noqa: F811
    acct = "HSBC current account ••5678"
    add_statement(acct, "current", "2026-11-27",
                  monthly("Netflix", "VIS", [12.99] * 11)
                  + monthly("TESCO STORES 4471", ")))", [50] * 11)
                  + [("2026-11-20", "TESCO STORES 4471", ")))", 400.0)]       # unusually large
                  + [("2026-11-24", "GYMBOX", "VIS", 60.0), ("2026-11-25", "GYMBOX", "VIS", 60.0)]   # duplicate, new
                  + [(f"2026-11-{d:02d}", "TFL TRAVEL CH", "VIS", 29.1) for d in (16, 17, 18, 19)])  # fare cap: a habit
    add_statement("MBNA card ••4410", "card", "2026-11-20",
                  [("2026-07-02", "NON-STERLING PURCHASE FEE", "", 33.40), ("2026-06-29", "CASH FEE", "", 6.9)],
                  {"bank": "MBNA", "balance": 100.0, "promos": []})
    found = "\n".join(review.anomalies(NOW))
    assert "Possible duplicate: Gymbox £60.00 on HSBC ••5678 on 2026-11-24 and 2026-11-25" in found
    assert "Unusually large: Tesco Stores £400.00 on 2026-11-20 (HSBC ••5678); usually £50.00" in found
    assert "Tfl Travel" not in found.split("New payee")[0]
    assert "New payee in the last 60 days: Gymbox, 2 payment(s), £120.00" in found
    assert "£33.40 in foreign-currency fees (1 charges)" in found and "£6.90 in cash fees" in found

    monkeypatch.setattr(ask, "models", lambda s: ["ollama_chat/qwen3.5:27b"])
    monkeypatch.setattr(review.agent, "complete", lambda s, m, msgs: (json.dumps({"summary": "Mostly fine.", "insights": [
        {"severity": "high", "title": "Double gym charge", "detail": "GYMBOX took £60 twice.", "saving_per_year": "60",
         "action": {"type": "open", "page": "money"}},
        {"severity": "urgent!", "title": "Fees", "detail": "x", "saving_per_year": "lots", "action": {"type": "open", "page": "evil"}},
        {"severity": "low", "title": "Pay it", "detail": "y", "action": {"type": "done", "item": 1}},
        {"title": ""}]}), 5))
    res = review.run(now=NOW)
    assert res["insights"] == [
        {"severity": "high", "title": "Double gym charge", "detail": "GYMBOX took £60 twice.", "saving": 60.0,
         "action": {"type": "open", "label": "Open money", "url": "/money"}},
        {"severity": "medium", "title": "Fees", "detail": "x", "saving": None, "action": None},
        {"severity": "low", "title": "Pay it", "detail": "y", "saving": None, "action": None}]
    assert get_settings()["money_review"]["summary"] == "Mostly fine." and not review.state["running"]
    assert review.run("openai/nope", now=NOW)["error"].startswith("That model isn't available")
