"""Ask Narada in the app: facts sent to the model, and the model's suggested actions checked before use."""
import json

from mailagent import ask, assistant
from test_money import NOW, add_statement, s  # noqa: F401  (s is the temporary-database fixture)


def test_facts_answer_and_actions(s, monkeypatch):  # noqa: F811
    add_statement("MBNA card ••4410", "card", "2026-11-20",
                  [("2026-11-14", "PAYMENT RECEIVED", "", -92.10), ("2026-11-10", "BETFAIR.COM", "", 9.99)],
                  {"bank": "MBNA", "balance": 3105.40, "minimum": 92.10, "debit": 92.10, "due": "2026-12-14", "promos": []})
    add_statement("MBNA card ••3021", "card", "2026-06-17", [], {"bank": "MBNA", "balance": 2410.75, "promos": [
        {"name": "Balance Transfers (Promotional)", "rate": "0.0000", "balance": 2105.30, "ends": "2027-09-15"}]})
    item_id, _ = assistant.add_item(s, "bill", "Council tax", NOW.replace(day=20), "£180", now=NOW)
    monkeypatch.setattr(ask, "models", lambda s: ["ollama_chat/qwen3.5:27b"])
    seen = {}

    def fake(s, model, msgs):
        seen["system"] = msgs[0]["content"]
        return "<think>hm</think>" + json.dumps({"answer": "£92.10 goes out on Mon 14 Dec.", "actions": [
            {"type": "remind", "label": "Remind me", "title": "MBNA payment", "due": "2026-12-14", "kind": "bill"},
            {"type": "remind", "title": "In the past", "due": "2025-01-01"},           # dropped: already gone
            {"type": "done", "item": f"#{item_id}"},
            {"type": "done", "item": 9999},                                              # dropped: no such item
            {"type": "open", "page": "money"}, {"type": "open", "page": "http://evil"}]}), 10

    monkeypatch.setattr(ask.agent, "complete", fake)
    res = ask.ask("when is my MBNA due?", "ollama_chat/qwen3.5:27b", now=NOW)
    assert res["answer"] == "£92.10 goes out on Mon 14 Dec."
    assert [a["type"] for a in res["actions"]] == ["remind", "done", "open"]
    assert res["actions"][2]["url"] == "/money"
    assert "payment due Mon 14 Dec 2026: £92.10 by Direct Debit" in seen["system"]
    assert "payments received: 2026-11-14 £92.10" in seen["system"]
    assert "- MBNA card ••4410 2025-12-01 to 2026-11-20: balance £3,105.40, due 2026-12-14" in seen["system"]
    assert ("- MBNA Balance Transfers (Promotional): one offer on MBNA card ••3021, first shown on the statement ending "
            "2026-06-17, £2,105.30 at 0% until 2027-09-15. Down to £2,105.30 on 2026-06-17. NOT running now: gone from "
            "MBNA statements after 2026-06-17 (paid off or moved).") in seen["system"]
    assert "Council tax" in seen["system"] and "BETFAIR" not in seen["system"].upper()  # private payees stay masked

    assert ask.ask("hi", "openai/not-offered", now=NOW)["answer"].startswith("That model isn't available")

    assert ask.act(res["actions"][0], NOW).startswith("🔔 Added MBNA payment due Mon 14 Dec")
    assert ask.act(res["actions"][1], NOW) == "✅ Marked done: Council tax."
    assert ask.act(res["actions"][1], NOW) == "That action can't be done any more."  # clicked twice
