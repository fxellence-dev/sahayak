"""Money: statement parsing, regular payments, card reminders. Made-up data only, never real statements."""
import json
from datetime import date, datetime

import pytest

from mailagent import db as dbmod, money, statements

NOW = datetime(2026, 12, 13, 10, 0)

HSBC = """
                                    Payments  In                          £3,000.00
                                    Payments  Out                         £1,099.80
28 October to 27 November 2026
Mr A Person                      40-00-00        12345678     725
27 Oct 26                           BALANCE BROUGHT FORWARD                                  1,000.00
28 Oct 26              DD        BRITISH GAS                    231.80
                       VIS       INT'L 0000079646
                                 APPLE.COM/BILL
                                 08001076285                        19.99                       748.21
29 Oct 26              CR        ACME PAYROLL                                 3,000.00
                       VIS       Temu.com
                                 Dublin                             40.00                     3,788.21
02 Nov 26              BP        Sam Landlord
                                 Rent                              848.01                     2,940.20
"""


def test_hsbc_reads_payees_and_uses_the_balance_to_find_refunds():
    st = statements.hsbc(HSBC)
    assert st["account"] == "HSBC current account ••5678" and st["start"] == date(2026, 10, 28)
    got = [(t["description"], t["amount"]) for t in st["txns"]]
    # Temu is a refund: nothing marks it except the running balance
    assert got == [("BRITISH GAS", 231.80), ("APPLE.COM/BILL", 19.99), ("ACME PAYROLL", -3000.0),
                   ("Temu.com", -40.0), ("Sam Landlord Rent", 848.01)]
    assert not st["ok"]  # statement says £3,000 in: the refund makes it £3,040, so the check catches the mismatch


def test_payee_names():
    assert money.payee("AMZNMKTPLACE*B24HR3UV4") == "AMAZON"
    assert money.payee("CKO*TEMU 523172") == "TEMU"
    assert money.payee("TESCO STORES 4471") == "TESCO STORES"
    assert money.nice("ANYTOWN BC CENTRAL") == "Anytown Borough Council"
    assert money.nice("APPLE.COM/BILL") == "Apple (App Store, iCloud)"


@pytest.fixture
def s(tmp_path, monkeypatch):
    monkeypatch.setattr(dbmod, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(dbmod, "_local", type(dbmod._local)())
    return dbmod.get_settings()


def add_statement(account, kind, end, txns, meta=None):
    sid = dbmod.db().execute(
        "INSERT INTO statements(file, sha, account, kind, start, end, ok, meta, imported) VALUES(?,?,?,?,?,?,1,?,?)",
        ("f.pdf", f"{account}{end}", account, kind, "2025-12-01", end, json.dumps({**(meta or {}), "v": money.META_VERSION}),
         "now")).lastrowid
    dbmod.db().executemany("INSERT INTO txns(statement_id, account, date, description, type, amount) VALUES(?,?,?,?,?,?)",
                           [(sid, account, d, desc, typ, amt) for d, desc, typ, amt in txns])


def monthly(desc, typ, amounts, day=5):
    return [(f"2026-{m:02d}-{day:02d}", desc, typ, a) for m, a in zip(range(1, 13), amounts)]


def test_regular_payments_price_changes_and_two_subscriptions_from_one_company(s):
    acct = "HSBC current account ••5678"
    add_statement(acct, "current", "2026-11-27",
                  monthly("Netflix", "VIS", [12.99] * 8 + [13.99] * 3)                 # price rise
                  + monthly("APPLE.COM/BILL", "VIS", [0.99] * 11, day=2)               # two Apple subscriptions
                  + monthly("APPLE.COM/BILL", "VIS", [19.99] * 11, day=2)
                  + monthly("BRITISH GAS", "DD", [180, 231.80, 90, 120, 60, 55, 50, 60, 95, 150, 231.80])
                  + monthly("TESCO STORES 4471", ")))", [50] * 11)                      # groceries: not a bill
                  + [("2026-06-19", "PUREGYM", "DD", 46.5)]                         # one Direct Debit a year
                  + [("2026-07-31", "ACME INSURANCE", "VIS", 389.20)]              # yearly insurance paid by card
                  + [("2026-05-23", "DVLA AMEX VEHICLE TAX W SWANSEA", "", 615.0)]
                  + monthly("OLD GYM", "DD", [30] * 4))                                # stopped in April
    regs = {r["name"]: r for r in money.regular(NOW)}
    assert regs["Netflix"]["previous"] == 12.99 and regs["Netflix"]["amount"] == 13.99
    assert regs["Netflix"]["next"] == date(2027, 1, 5)
    assert {"Apple (App Store, iCloud) £0.99", "Apple (App Store, iCloud) £19.99"} <= set(regs)
    assert regs["British Gas"]["previous"] is None                                   # energy varies: not a price change
    assert "Tesco Stores" not in regs
    assert regs["Puregym"]["cadence"] == "yearly" and regs["Puregym"]["guessed"]
    assert not regs["Old Gym"]["active"]
    assert regs["Acme Insurance"]["next"] == date(2027, 7, 31) and regs["DVLA car tax"]["cadence"] == "yearly"
    money.set_pref("payee:NETFLIX", category="Transfers")                               # the user's correction wins
    assert "Netflix" not in {r["name"] for r in money.regular(NOW)}


def test_card_payment_offer_and_fee_reminders_follow_new_statements(s):
    meta = {"balance": 812.5, "minimum": 25.0, "debit": 25.0, "due": "2026-12-18", "fee_date": "2027-02-01",
            "promos": [{"name": "Balance Transfers (Promotional)", "rate": "0.0000", "balance": 2000.0, "ends": "2027-09-15"}]}
    add_statement("MBNA card ••4410", "card", "2026-11-23", [], meta)
    add_statement("MBNA card ••3021", "card", "2026-06-17", [], {**meta, "due": "2026-12-20"})  # old card: stale
    money.sync_items(s, NOW)
    items = {r["title"]: r for r in dbmod.db().execute("SELECT * FROM items")}
    assert set(items) == {"MBNA card ••4410 payment", "MBNA card ••4410: Balance Transfers (Promotional) 0% ends",
                          "MBNA card ••4410 annual card fee"}
    assert items["MBNA card ••4410 payment"]["amount"] == \
        "£25.00 by Direct Debit · £787.50 stays on the card and is charged interest"
    assert money.overview(NOW)["coming"][0]["amount"] == 25.0                          # what leaves the bank, not the balance
    money.sync_items(s, NOW)                                                           # running again adds nothing
    assert dbmod.db().execute("SELECT count(*) FROM items").fetchone()[0] == 3
    add_statement("MBNA card ••4410", "card", "2026-12-23", [], {**meta, "due": "2027-01-18", "balance": 99.0})
    money.sync_items(s, NOW)                                                           # next month: same item moves on
    pay = dbmod.db().execute("SELECT * FROM items WHERE title='MBNA card ••4410 payment'").fetchall()
    assert len(pay) == 1 and pay[0]["due"] == "2027-01-18T09:00" and pay[0]["amount"].startswith("£25.00")


def test_remind_button_and_folder_scan(s, tmp_path, monkeypatch):
    add_statement("HSBC current account ••5678", "current", "2026-11-27", monthly("Spotify", "VIS", [12.99] * 11, day=9))
    key = money.regular(NOW)[0]["key"]
    msg = money.remind(key, True, NOW)
    assert msg.startswith("🔔 Reminder set") and "Narada will message you on Thu 07 Jan at 09:00" in msg
    item = dbmod.db().execute("SELECT * FROM items").fetchone()
    assert (item["title"], item["due"], item["recur"]) == ("Spotify", "2027-01-09T09:00", "monthly")
    money.remind(key, False, NOW)
    assert dbmod.db().execute("SELECT count(*) FROM items").fetchone()[0] == 0

    folder = tmp_path / "statements"
    folder.mkdir()
    (folder / "junk.pdf").write_bytes(b"not a pdf")
    monkeypatch.setattr(money, "folder", lambda: folder)
    posted = []
    new = money.scan(posted.append, NOW)
    assert len(new) == 1 and not new[0]["ok"] and "Couldn't use" in posted[0]["blocks"][-2]["text"]["text"]
    assert money.scan(posted.append, NOW, force=True) == []                            # the same file is never read twice


TESCO = """
                          Previous balance          £ 100.00
                          New balance               £ 297.99
                          24 October - 23 November 2026
      Trans    Post     Description                                         Amount
      23 OCT   26 OCT   76500001     HARBOUR PHARMACY      SEASIDE      PRT
                        2.30 EUR EXCHANGE RATE 1.139                         £2.02
                        2.75% FOREIGN EXCHANGE FEE ON THIS TRANSACTION       £0.05
      30 OCT   31 OCT   26500002     TESCO STORES 4471     ANYTOWN           £79.10
      02 NOV   05 NOV   22800003     CORNER SUPERMARKET    ANYTOWN   GBR     £48.60
      17 NOV   17 NOV   DIRECT DEBIT PAYMENT - THANK YOU                     -£25.00
      20 NOV   21 NOV   08900004     TESCO STORES 4471     ANYTOWN           £39.95
      23 NOV   23 NOV   INTEREST - SEE SUMMARY                               £53.27
"""


def test_tesco_reads_shop_names_not_reference_numbers():
    st = statements.tesco(TESCO)
    assert st["ok"] and st["start"] == date(2026, 10, 24)
    assert [t["description"] for t in st["txns"]] == [
        "HARBOUR PHARMACY", "2.75% FOREIGN EXCHANGE FEE ON THIS TRANSACTION", "TESCO STORES 4471", "CORNER SUPERMARKET",
        "DIRECT DEBIT PAYMENT - THANK YOU", "TESCO STORES 4471", "INTEREST - SEE SUMMARY"]


def test_private_payees_are_masked_everywhere(s):
    acct = "MBNA card ••4410"
    add_statement(acct, "card", "2026-11-17", monthly("BETFAIR K", "", [15.00] * 11, day=4)
                  + monthly("Spotify", "", [12.99] * 11, day=9))
    regs = [r["name"] for r in money.regular(NOW)]
    label = money.masked("BETFAIR")
    assert label in regs and not any("BETFAIR" in n.upper() for n in regs)          # private by default
    txns = money.transactions(NOW)
    assert not any("BETFAIR" in (t["n"] + t["r"]).upper() for t in txns)             # not even in the page's data
    assert "BETFAIR" not in money.answer("subscriptions", NOW).upper()               # nor in Narada's replies

    key = next(r["key"] for r in money.regular(NOW) if r["name"] == "Spotify")
    money.remind(key, True, NOW)
    money.set_pref("payee:SPOTIFY", private=1)                                         # any payee, on request
    money.sync_items(s, NOW)
    assert dbmod.db().execute("SELECT title FROM items").fetchone()["title"] == money.masked("SPOTIFY")
    money.set_pref("payee:BETFAIR", private=0)                                        # and back
    assert "Betfair" in [r["name"] for r in money.regular(NOW)]
    assert {x["name"] for x in money.private_payees()} == {"Spotify"}
    assert money.resolve(money.masked("SPOTIFY")) == "SPOTIFY"                         # the page sends labels, not names
    token = next(r["token"] for r in money.regular(NOW) if r["payee"] == "SPOTIFY")
    assert "SPOTIFY" not in token and money.resolve(token, NOW) == key
