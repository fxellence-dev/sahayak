"""Financial control plan, built from the statement PDFs in the statements folder.

Finds regular payments (subscriptions, phone, internet, utilities, insurance, loans, rent), credit card
payments due, 0% offers ending and card fees, and keeps Narada's reminders in step with each new statement.
Plain code on this Mac: no model and no network. Drop a new month's PDFs in the folder and it updates.
"""
import hashlib
import json
import re
import statistics
import threading
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

from dateutil.relativedelta import relativedelta

from . import agent, statements
from .db import db, get_settings

DEFAULT_DIR = Path(__file__).resolve().parent.parent / "statements"

# First match wins. Checked against the payee name, upper case.
CATEGORIES = [
    ("Car tax & MOT", ":red_car:", r"DVLA|VEHICLE TAX|\bMOT\b"),  # first: "DVLA AMEX VEHICLE TAX" isn't an Amex repayment
    ("Card payments", ":credit_card:", r"AMERICAN EXP|\bAMEX\b|MBNA|TESCO BANK|HSBC CREDIT CARD|BARCLAYCARD|CAPITAL ONE|"
                                       r"PAYMENT RECEIVED|DIRECT DEBIT PAYMENT"),
    ("Savings & investments", ":moneybag:", r"TRADING ?212|\bISA\b|NUTMEG|PREMIUM BONDS|NS&I"),
    ("Rent & mortgage", ":house:", r"\bRENT\b|MORTGAGE|LETTINGS"),
    ("Council tax", ":classical_building:", r"COUNCIL|\bBC CENTRAL\b|BOROUGH"),
    ("Energy & water", ":zap:", r"OCTOPUS|BRITISH GAS|\bEDF\b|E\.?ON|\bOVO\b|SCOTTISH POWER|SSE\b|WATER\b"),
    ("Phone", ":iphone:", r"VODAFONE|\bEE\b|\bO2\b|\bTHREE\b|GIFFGAFF|LEBARA|LYCA|TESCO MOBILE|SKY MOBILE|VOXI|SMARTY|ID MOBILE"),
    ("Internet & TV", ":tv:", r"\bBT\b|\bSKY\b|VIRGIN MEDIA|TALKTALK|HYPEROPTIC|PLUSNET|NOW TV|TV LICENCE"),
    ("Insurance", ":shield:", r"AVIVA|ADMIRAL|DIRECT LINE|CHURCHILL|\bAXA\b|BUPA|LEGAL & GENERAL|INSUR|\bLV\b|HASTINGS|"
                              r"ESURE|AGEAS|ZURICH|ALLIANZ|1ST CENTRAL|MORE TH|SAGA"),
    ("Loans & finance", ":bank:", r"\bLOAN\b|FINANCE|PAYPAL CREDIT|ZOPA|CLEARPAY"),
    ("Subscriptions", ":repeat:", r"NETFLIX|SPOTIFY|DISNEY|APPLE\.COM|AMAZON PRIME|PRIME VIDEO|YOUTUBE|GOOGLE|MICROSOFT|ADOBE|"
                                  r"AUDIBLE|PATREON|OPENAI|CHATGPT|ANTHROPIC|CLAUDE|\bAWS\b|DROPBOX|"
                                  r"PLAYSTATION|XBOX|NINTENDO|PAYPAL PAYMENT"),
    ("Gym & leisure", ":muscle:", r"PUREGYM|\bGYM\b|DAVID LLOYD|NUFFIELD|LEISURE|CINEMA|ODEON|\bVUE\b"),
    ("Groceries", ":shopping_trolley:", r"TESCO|ASDA|SAINSBURY|LIDL|ALDI|MORRISONS|WAITROSE|\bM&S\b|CO-OP|SUPERMARKET"),
    ("Eating out", ":fork_and_knife:", r"PRET|DELIVEROO|JUST EAT|UBER EATS|PIZZA|MCDONALD|COSTA|STARBUCKS|NANDO|"
                                       r"RESTAURANT|CAFE|KFC|GREGGS"),
    ("Transport", ":car:", r"\bTFL\b|TRAINLINE|\bGWR\b|PAYBYPHONE|\bSHELL\b|\bESSO\b|\bUBER\b|PARKING|RINGGO|AIRPORT"),
    ("Home & garden", ":hammer_and_wrench:", r"B & Q|\bB&Q\b|HOMEBASE|WICKES|SCREWFIX|TOOLSTATION|THE RANGE|IKEA|"
                                             r"DUNELM|BUILDERS|CONSTRUCTION|PLUMB|ELECTRIC(?!ITY)"),
    ("Shopping", ":shopping_bags:", r"AMAZON|TEMU|EBAY|ARGOS|JOHN LEWIS|\bNEXT\b"),
    ("Fees & interest", ":receipt:", r"INTEREST|\bFEE\b|NON.?STERLING|CHARGE"),
]
EMOJI = {name: emoji for name, emoji, _ in CATEGORIES} | {"Transfers": ":left_right_arrow:", "Income": ":moneybag:",
                                                            "Other": ":grey_question:"}
NOT_SPENDING = {"Card payments", "Savings & investments", "Transfers"}  # money moving between your own accounts
EVERYDAY = {"Groceries", "Eating out", "Transport", "Shopping", "Home & garden", "Fees & interest"}  # regular only if a Direct Debit
DEBIT_TYPES = {"DD": "Direct Debit", "SO": "Standing order"}
CADENCES = {"weekly": (5, 9, relativedelta(weeks=1), 52 / 12), "monthly": (25, 36, relativedelta(months=1), 1),
            "quarterly": (80, 100, relativedelta(months=3), 1 / 3), "yearly": (340, 390, relativedelta(years=1), 1 / 12)}
META_VERSION = 3  # bump when statements keep more details: older ones are read again
_seen = {}  # file -> (size, mtime), so the folder check every 30 s costs nothing
_scan_lock = threading.Lock()  # the 30 s loop and the Read folder now button must not read the same file twice


# ---------- payees ----------

def payee(description):
    """'AMZNMKTPLACE*B24HR3UV4' -> 'AMAZON', 'CKO*TEMU 523172' -> 'TEMU', 'TESCO STORES 1234' -> 'TESCO STORES'."""
    s = description.upper()
    s = re.sub(r"^(CKO|SP|SQ|IZ|ZTL|SUMUP|PP)\s*\*\s*", "", s)  # card payment processors in front of the shop
    s = re.sub(r"^(AMZNMKTPLACE|AMAZON\.CO\.UK|AMZN MKTP|AMAZON MKTPL).*", "AMAZON", s)
    s = s.split("*")[0]
    words = [w for w in re.sub(r"[^A-Z&./ ]", " ", s).split() if len(w) > 1 or w == "&"]
    return " ".join(words[:3]) or description.upper()[:24]


NAMES = [  # payee -> a name people recognise; anything else is title-cased
    (r"^APPLE\.COM", "Apple (App Store, iCloud)"), (r"^AWS", "Amazon Web Services"),
    (r"^TV LICENCE", "TV Licence"), (r"^(\w+) BC CENTRAL", r"\1 Borough Council"),
    (r"^SPOTIFY", "Spotify"), (r"^NETFLIX", "Netflix"), (r"^DVLA", "DVLA car tax"),
    (r"^ANTHROPIC", "Claude (Anthropic)"), (r"^AMAZON PRIME", "Amazon Prime"),
]


# Shown as "Private payment #XXXX" unless you choose otherwise: adult content, dating and betting.
SENSITIVE = (r"ONLYFANS|FANSLY|PORNHUB|CHATURBATE|STRIPCHAT|BRAZZERS|MANYVIDS|JUSTFOR\.?FANS|LOYALFANS|ADULTWORK|"
             r"TINDER|BUMBLE|HINGE|GRINDR|MATCH\.COM|ASHLEY ?MADISON|FEELD|BET365|PADDY ?POWER|WILLIAM HILL|"
             r"LADBROKES|BETFAIR|SKY ?BET|POKERSTARS|BETFRED|\bCORAL\b|\b888\b")


def is_private(name, p=None):
    p = prefs() if p is None else p
    pref = p.get(f"payee:{name}")
    if pref and pref["private"] is not None:
        return bool(pref["private"])
    return bool(re.search(SENSITIVE, name))


def masked(name):
    """A stable label that doesn't give the name away, so two private payees stay apart."""
    return f"Private payment #{hashlib.sha256(('payee:' + name).encode()).hexdigest()[:4].upper()}"


def resolve(token, now=None):
    """The page sends private payees' masked labels instead of names: turns a label (or a regular payment's
    token) back into the real payee or key. Anything else is returned as it is."""
    if not token.startswith("Private payment #"):
        return token
    if "|" in token:
        return next((r["key"] for r in regular(now or datetime.now(), include_ignored=True) if r["token"] == token), token)
    names = {payee(r["description"]) for r in db().execute("SELECT DISTINCT description FROM txns")}
    return next((n for n in names if masked(n) == token), token)


def private_payees():
    p = prefs()
    names = {payee(r["description"]) for r in db().execute("SELECT DISTINCT description FROM txns")}
    return sorted(({"payee": n, "label": masked(n), "name": plain_name(n)} for n in names if is_private(n, p)),
                  key=lambda x: x["label"])


def nice(name, p=None):
    """The name shown on screen and in Slack: masked for private payees."""
    return masked(name) if is_private(name, p) else plain_name(name)


def plain_name(name):
    for rx, label in NAMES:
        if re.search(rx, name):
            return re.sub(f"(?:{rx}).*", label, name).title() if "\\1" in label else label
    return re.sub(r"\b(LTD|LIMITED|PLC|UK)\b", "", name).title().strip()


def category_names():
    return [c for c, _, _ in CATEGORIES] + ["Transfers", "Income", "Other"]


def prefs():
    return {r["key"]: r for r in db().execute("SELECT * FROM money_prefs").fetchall()}


def category(name, amount, p=None):
    p = prefs() if p is None else p
    if f"payee:{name}" in p and p[f"payee:{name}"]["category"]:
        return p[f"payee:{name}"]["category"]
    for cat, _, rx in CATEGORIES:
        if re.search(rx, name):
            return cat
    return "Income" if amount < 0 else "Other"


def set_pref(key, **values):
    db().execute("INSERT INTO money_prefs(key) VALUES(?) ON CONFLICT(key) DO NOTHING", (key,))
    for col, v in values.items():
        db().execute(f"UPDATE money_prefs SET {col}=? WHERE key=?", (v, key))


# ---------- reading the folder ----------

def folder():
    return Path(get_settings()["statements_dir"] or DEFAULT_DIR).expanduser()


def import_file(path, sha, now):
    """Reads one PDF. A statement for a period already read (a re-download) replaces the old one."""
    stamp = now.isoformat(timespec="seconds")
    try:
        st = statements.parse(path)
    except Exception as e:  # recorded, so a PDF we can't read is listed once and not retried every 30 s
        db().execute("INSERT INTO statements(file, sha, ok, check_text, imported) VALUES(?,?,0,?,?)",
                     (path.name, sha, f"{type(e).__name__}: {e}", stamp))
        return {"file": path.name, "ok": False, "check": str(e), "account": None}
    for old in db().execute("SELECT id FROM statements WHERE account=? AND start=? AND end=?",
                            (st["account"], st["start"].isoformat(), st["end"].isoformat())).fetchall():
        db().execute("DELETE FROM txns WHERE statement_id=?", (old["id"],))
        db().execute("DELETE FROM statements WHERE id=?", (old["id"],))
    meta = {k: (v.isoformat() if isinstance(v, date) else v) for k, v in st.items()
            if k in ("balance", "minimum", "debit", "due", "fee_date", "bank", "limit", "est_interest")}
    meta["v"] = META_VERSION
    meta["promos"] = [{**p, "ends": p["ends"].isoformat()} for p in st.get("promos", [])]
    sid = db().execute(
        "INSERT INTO statements(file, sha, account, kind, start, end, ok, check_text, meta, imported) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (path.name, sha, st["account"], st["kind"], st["start"].isoformat(), st["end"].isoformat(), int(st["ok"]),
         st["check"], json.dumps(meta), stamp)).lastrowid
    db().executemany("INSERT INTO txns(statement_id, account, date, description, type, amount) VALUES(?,?,?,?,?,?)",
                     [(sid, st["account"], t["date"].isoformat(), t["description"], t["type"], round(t["amount"], 2))
                      for t in st["txns"]])
    return {"file": path.name, "ok": st["ok"], "check": st["check"], "account": st["account"], "kind": st["kind"],
            "end": st["end"]}


def scan(post=None, now=None, force=False):
    """Reads PDFs added to the folder since last time, updates reminders and tells Narada. Returns what was read."""
    with _scan_lock:
        return _scan(post, now or datetime.now(), force)


def _scan(post, now, force):
    # Statements read by an older version (fewer details kept): read them again, once, without a Slack message.
    old = db().execute("SELECT id FROM statements WHERE ok=1 AND meta NOT LIKE ?", (f'%"v": {META_VERSION}%',)).fetchall()
    for r in old:
        db().execute("DELETE FROM txns WHERE statement_id=?", (r["id"],))
        db().execute("DELETE FROM statements WHERE id=?", (r["id"],))
    if old:
        _seen.clear()
        post = None
    where = folder()
    files = sorted(where.glob("*.pdf")) if where.is_dir() else []
    new = []
    before = {c["key"]: c for c in regular(now)} if files else {}
    for f in files:
        st = f.stat()
        sig = (st.st_size, st.st_mtime)
        if _seen.get(f) == sig and not force:
            continue
        sha = hashlib.sha256(f.read_bytes()).hexdigest()
        _seen[f] = sig
        if not db().execute("SELECT 1 FROM statements WHERE sha=?", (sha,)).fetchone():
            new.append(import_file(f, sha, now))
    if new:
        sync_items(get_settings(), now)
        if post:
            post(import_message(new, before, now))
            if any(n["ok"] for n in new):
                from . import review  # the AI review reads money: imported here, not at the top
                review.in_background(post)
    return new


# ---------- regular payments ----------

def cadence(dates):
    """'monthly' etc. when the gaps between payments are steady, else None."""
    if len(dates) < 2:
        return None
    gaps = [(b - a).days for a, b in zip(dates, dates[1:])]
    mid = statistics.median(gaps)
    for name, (lo, hi, _, _) in CADENCES.items():
        if lo <= mid <= hi and sum(lo <= g <= hi for g in gaps) >= 0.6 * len(gaps):
            return name
    return None


def yearly_kind(cat, amount):
    """Paid once a year by card: insurance, car tax, and bigger annual subscriptions (seen once in 12 months)."""
    return cat in ("Insurance", "Car tax & MOT") or (cat == "Subscriptions" and amount >= 50)


def series(rows, cat=""):
    """Splits one payee's payments into regular series: one series when they come steadily (even if the amount
    varies, like energy), else one per amount (Apple charging 0.99 and 19.99 monthly for two subscriptions)."""
    debit = any(r["type"] in DEBIT_TYPES for r in rows)
    need = 2 if debit else 3  # a card payment needs three months in a row to count as a subscription
    dates = sorted({r["date"] for r in rows})
    found, by_amount = [], defaultdict(list)
    for r in rows:
        by_amount[r["amount"]].append(r)
    for amount, rs in by_amount.items():
        c = cadence(sorted({r["date"] for r in rs}))
        if c and len(rs) >= need:
            found.append((c, rs, f"{amount:.2f}"))
    whole = cadence(dates)
    fixed = sum(len(rs) for _, rs, _ in found)
    concurrent = len(rows) > len(dates) * 1.2  # several payments on the same days: separate subscriptions
    if whole and len(dates) >= need and (not concurrent or len(found) < 2 or fixed < 0.6 * len(rows)):
        return [(whole, rows, "")]  # one series; a new price shows as "was £x" (energy and usage-based vary)
    if not found and len(dates) == 1 and (debit or yearly_kind(cat, rows[0]["amount"])):  # once in a year: yearly
        found.append(("yearly", rows, "?"))
    return found


def regular(now, include_ignored=False):
    """Every regular payment found in the statements, newest first within each category."""
    p = prefs()
    rows = db().execute("SELECT date, description, type, amount, account FROM txns WHERE amount>0 ORDER BY date").fetchall()
    ends = {r["account"]: date.fromisoformat(r["e"]) for r in
            db().execute("SELECT account, max(end) AS e FROM statements WHERE ok=1 GROUP BY account")}
    by_payee = defaultdict(list)
    for r in rows:
        by_payee[(payee(r["description"]), r["account"])].append(
            {"date": date.fromisoformat(r["date"]), "type": r["type"], "amount": r["amount"]})
    out = []
    for (name, account), rs in by_payee.items():
        cat = category(name, 1, p)
        if cat in NOT_SPENDING or cat == "Fees & interest":  # card repayments: the Credit cards panel has them
            continue
        if cat in EVERYDAY and not any(r["type"] in DEBIT_TYPES for r in rs):
            continue
        for how, srs, tag in series(rs, cat):
            key = f"{name}|{account}|{tag}"
            pref = p.get(key)
            if pref and pref["ignored"] and not include_ignored:
                continue
            srs = sorted(srs, key=lambda r: r["date"])
            last, step, per_month = srs[-1], CADENCES[how][2], CADENCES[how][3]
            nxt = last["date"] + step
            while nxt < now.date():
                nxt += step
            amounts = [r["amount"] for r in srs]
            # a fixed price that moved in the last 3 payments: steady before, then more than pennies different
            i = len(amounts) - 1
            while i > 0 and amounts[i - 1] == amounts[-1]:
                i -= 1
            changed = 2 <= i and len(amounts) - i <= 3 and amounts[i - 1] == amounts[i - 2] and \
                abs(amounts[-1] - amounts[i - 1]) >= max(0.5, 0.02 * amounts[i - 1])
            span = (CADENCES[how][1] * 1.5 + 5)
            out.append({
                "key": key, "payee": name, "account": account, "category": cat,
                # what the page sends back: for a private payee, without the name (see resolve)
                "token": f"{masked(name)}|{account}|{tag}" if is_private(name, p) else key,
                "payee_token": masked(name) if is_private(name, p) else name,
                "name": nice(name, p) + (f" £{tag}" if tag not in ("", "?") else ""),
                "emoji": EMOJI.get(cat, ":grey_question:"), "cadence": how, "guessed": tag == "?",
                "amount": last["amount"], "previous": amounts[i - 1] if changed else None,
                "per_month": round(statistics.mean(amounts[-3:]) * per_month, 2),
                "last": last["date"], "next": nxt, "count": len(srs),
                "how": next((DEBIT_TYPES[r["type"]] for r in srs if r["type"] in DEBIT_TYPES), "Card"),
                "active": (ends.get(account, last["date"]) - last["date"]).days <= span,
                "ignored": bool(pref and pref["ignored"]), "item_id": pref["item_id"] if pref else None,
                "history": [(r["date"], r["amount"]) for r in srs],
            })
    order = [c for c, _, _ in CATEGORIES] + ["Other"]
    return sorted(out, key=lambda c: (order.index(c["category"]) if c["category"] in order else 99, -c["per_month"]))


# ---------- credit cards ----------

def cards(now=None):
    """The latest statement of each card: balance, payment due, minimum, 0% offers, fee date.
    A card with no statement for 45 days after the newest one (replaced or closed) is marked stale."""
    rows = db().execute("SELECT * FROM statements s WHERE kind='card' AND ok=1 AND end=("
                        "SELECT max(end) FROM statements WHERE account=s.account AND ok=1) ORDER BY account").fetchall()
    newest = max((date.fromisoformat(r["end"]) for r in rows), default=None)
    out = []
    for r in rows:
        m = json.loads(r["meta"] or "{}")
        end = date.fromisoformat(r["end"])
        out.append({"account": r["account"], "end": end, "balance": m.get("balance"), "minimum": m.get("minimum"),
                    "debit": m.get("debit"), "limit": m.get("limit"), "est_interest": m.get("est_interest"),
                    "due": date.fromisoformat(m["due"]) if m.get("due") else None,
                    "fee_date": date.fromisoformat(m["fee_date"]) if m.get("fee_date") else None,
                    "promos": [{**p, "ends": date.fromisoformat(p["ends"])} for p in m.get("promos", [])],
                    "stale": (newest - end).days > 45})
    return out


# ---------- reminders ----------

def upsert_item(s, provider, kind, title, due, amount, recur="", lead_days=None, now=None):
    """Keeps one Narada item per card payment, offer or regular payment in step with the newest statement.
    A date already marked done is not brought back."""
    from . import assistant
    stamp = due.isoformat(timespec="minutes")
    row = db().execute("SELECT * FROM items WHERE provider=? AND source='statement' ORDER BY id DESC LIMIT 1",
                       (provider,)).fetchone()
    if row and row["due"] == stamp:
        if row["status"] == "active" and (row["amount"], row["title"]) != (amount, title):  # e.g. made private
            db().execute("UPDATE items SET amount=?, title=? WHERE id=?", (amount, title, row["id"]))
        return row["id"]
    if row and row["status"] == "active":
        db().execute("UPDATE items SET due=?, amount=?, title=? WHERE id=?", (stamp, amount, title, row["id"]))
        assistant.schedule(row["id"], s, now)
        return row["id"]
    item_id, _ = assistant.add_item(s, kind, title, due, amount, recur, lead_days, source="statement", now=now,
                                    provider=provider)
    return item_id


def money_text(x):
    return f"£{x:,.2f}" if x is not None else ""


def going_out(card):
    """What actually leaves the bank on the due date: the Direct Debit if there is one, else the full balance."""
    return card["debit"] if card.get("debit") is not None else card["balance"]


def pay_text(card):
    if card.get("debit") is not None:
        rest = (card["balance"] or 0) - card["debit"]
        return f"{money_text(card['debit'])} by Direct Debit" + \
            (f" · {money_text(rest)} stays on the card and is charged interest" if rest > 0.005 else " (the full balance)")
    return f"{money_text(card['balance'])} to pay (no Direct Debit on the statement)" + \
        (f" · minimum {money_text(card['minimum'])}" if card["minimum"] else "")


def sync_items(s, now):
    """Card payments, 0% offers ending and card fees always get reminders (unless switched off on the Money page);
    regular payments get one when you press Remind."""
    p = prefs()
    at9 = lambda d: datetime.combine(d, datetime.min.time()).replace(hour=s["remind_hour"])
    for c in cards(now):
        if c["stale"] or (p.get(f"card:{c['account']}") and p[f"card:{c['account']}"]["ignored"]):
            continue
        if c["due"] and c["due"] >= now.date() and c["balance"]:
            amount = pay_text(c)
            upsert_item(s, f"card:{c['account']}", "bill", f"{c['account']} payment", at9(c["due"]), amount, now=now)
        for promo in c["promos"]:
            if promo["ends"] >= now.date():
                upsert_item(s, f"promo:{c['account']}:{promo['name']}", "renewal",
                            f"{c['account']}: {promo['name']} {promo['rate'].rstrip('0').rstrip('.')}% ends",
                            at9(promo["ends"]), money_text(promo["balance"]), lead_days=[60, 30, 14], now=now)
        if c["fee_date"] and c["fee_date"] >= now.date():
            upsert_item(s, f"fee:{c['account']}", "renewal", f"{c['account']} annual card fee", at9(c["fee_date"]),
                        "", lead_days=[30, 7], now=now)
    for r in regular(now):
        if r["item_id"]:
            item = db().execute("SELECT id FROM items WHERE id=?", (r["item_id"],)).fetchone()
            if not item:  # deleted on the Assistant page: that switches the reminder off
                set_pref(r["key"], item_id=None)
                continue
            upsert_item(s, f"regular:{r['key']}", "renewal" if r["cadence"] == "yearly" else "bill", r["name"],
                        at9(r["next"]), money_text(r["amount"]), now=now)


def remind(key, on, now=None):
    """The Remind button on a regular payment."""
    from . import assistant
    now, s = now or datetime.now(), get_settings()
    r = next((x for x in regular(now, include_ignored=True) if key in (x["key"], x["token"])), None)
    if not r:
        return "That payment is no longer in your statements."
    key = r["key"]
    if not on:
        if r["item_id"]:
            db().execute("DELETE FROM reminders WHERE item_id=?", (r["item_id"],))
            db().execute("DELETE FROM items WHERE id=?", (r["item_id"],))
        set_pref(key, item_id=None)
        return f"Reminders off for {r['name']}."
    lead = None if r["cadence"] == "yearly" else [2]  # yearly: your 14/7/3 days; monthly: 2 days before
    item_id = upsert_item(s, f"regular:{key}", "renewal" if r["cadence"] == "yearly" else "bill", r["name"],
                          datetime.combine(r["next"], datetime.min.time()).replace(hour=s["remind_hour"]),
                          money_text(r["amount"]), {"weekly": "weekly", "monthly": "monthly", "yearly": "yearly"}.get(
                              r["cadence"], ""), lead, now)
    set_pref(key, item_id=item_id)
    first = first_reminder(item_id)
    return (f"🔔 Reminder set: {r['name']} ({money_text(r['amount'])}) is next due {assistant.fmt_day(r['next'])}. " +
            (f"Narada will message you on {first:%a %d %b at %H:%M}." if first else
             "It's too close for an earlier reminder; Narada will message you on the day."))


def first_reminder(item_id):
    """When Narada will next message about this item, or None."""
    row = db().execute("SELECT min(fire_at) AS t FROM reminders WHERE item_id=? AND sent_at IS NULL",
                       (item_id,)).fetchone()
    return datetime.fromisoformat(row["t"]) if row and row["t"] else None


# ---------- totals ----------

def spending(now, months=12):
    """Per category: last full month, monthly average and total over the last `months` full months.
    Money moving between your own accounts and card repayments are left out, so nothing counts twice."""
    first_this = now.date().replace(day=1)
    start = first_this - relativedelta(months=months)
    earliest = db().execute("SELECT min(start) FROM statements WHERE ok=1").fetchone()[0]
    if earliest:  # a month only counts if the statements cover all of it (they usually start mid-month)
        e = date.fromisoformat(earliest)
        start = max(start, e.replace(day=1) + relativedelta(months=1) if e.day > 1 else e)
    last_month = first_this - relativedelta(months=1)
    p = prefs()
    cats = defaultdict(lambda: {"last": 0.0, "total": 0.0})
    monthly = defaultdict(lambda: {"in": 0.0, "out": 0.0})
    for r in db().execute("SELECT date, description, amount FROM txns WHERE date>=? AND date<?",
                          (start.isoformat(), first_this.isoformat())):
        cat = category(payee(r["description"]), r["amount"], p)
        if cat in NOT_SPENDING:
            continue
        month = r["date"][:7]
        monthly[month]["out" if r["amount"] > 0 else "in"] += abs(r["amount"])
        if r["amount"] > 0:
            cats[cat]["total"] += r["amount"]
            if r["date"] >= last_month.isoformat():
                cats[cat]["last"] += r["amount"]
    have = max(len(monthly), 1)
    rows = [{"category": c, "emoji": EMOJI.get(c, ""), "last": round(v["last"], 2), "total": round(v["total"], 2),
             "avg": round(v["total"] / have, 2)} for c, v in cats.items()]
    return sorted(rows, key=lambda r: -r["total"]), dict(sorted(monthly.items()))


def overview(now):
    regs = [r for r in regular(now) if r["active"]]
    by_cat = defaultdict(list)
    for r in regs:
        by_cat[r["category"]].append(r)
    soon = now.date() + timedelta(days=30)
    coming = [{"date": r["next"], "name": r["name"], "amount": r["amount"], "what": r["category"], "account": r["account"]}
              for r in regs if r["next"] <= soon]
    cs = [c for c in cards(now) if not c["stale"]]
    for c in cs:
        if c["due"] and now.date() <= c["due"] <= soon:
            coming.append({"date": c["due"], "name": f"{c['account']} payment", "amount": going_out(c),
                           "what": pay_text(c), "account": ""})
    committed = sum(r["per_month"] for r in regs)
    return {"regular": regs, "by_cat": by_cat, "coming": sorted(coming, key=lambda x: x["date"]), "cards": cs,
            "per_month": round(committed, 2), "per_year": round(committed * 12, 2),
            "card_total": round(sum(c["balance"] or 0 for c in cs), 2)}


# ---------- Slack ----------

def regular_line(r, now):
    change = f" :warning: was {money_text(r['previous'])}" if r["previous"] else ""
    how = {"weekly": "a week", "monthly": "a month", "quarterly": "a quarter", "yearly": "a year"}[r["cadence"]]
    return (f"{r['emoji']} *{agent.slack_escape(r['name'])}* {money_text(r['amount'])} {how}{change} · next "
            f"{fmt(r['next'], now)}{' (probably)' if r['guessed'] else ''}")


def fmt(d, now):
    days = (d - now.date()).days
    rel = "today" if days == 0 else "tomorrow" if days == 1 else f"in {days} days" if days > 0 else f"{-days} days ago"
    return f"{d:%a %d %b} ({rel})"


def card_line(c, now):
    parts = [f":credit_card: *{c['account']}*: {money_text(c['balance'])}"]
    if c["due"]:
        parts.append(f"due {fmt(c['due'], now)}: {pay_text(c)}")
    for p in c["promos"]:
        parts.append(f"{p['name']} {money_text(p['balance'])} at {p['rate'].rstrip('0').rstrip('.')}% until {p['ends']:%d %b %Y}")
    if c["fee_date"]:
        parts.append(f"annual fee on {c['fee_date']:%d %b %Y}")
    return " · ".join(parts)


def import_message(new, before, now):
    """What changed with the statements just read: card payments due, new regular payments, price changes."""
    ok = [n for n in new if n["ok"]]
    bad = [n for n in new if not n["ok"]]
    accounts = sorted({n["account"] for n in ok})
    text = f":page_facing_up: Read {len(ok)} new statement{'s' * (len(ok) != 1)}" + \
        (f": {', '.join(accounts)}" if accounts else "")
    blocks = [agent.b_section(f"*{text}*")]
    after = regular(now)
    added = [r for r in after if r["key"] not in before and r["active"]]
    moved = [r for r in after if r["previous"] and r["key"] in before and not before[r["key"]]["previous"]]
    if moved:
        blocks.append(agent.b_section("*:warning: Price changes*\n" + "\n".join(regular_line(r, now) for r in moved[:10])))
    if added:
        more = f"\n_…and {len(added) - 10} more on the Money page._" if len(added) > 10 else ""
        blocks.append(agent.b_section(f"*New regular payments ({len(added)})*\n" +
                                      "\n".join(regular_line(r, now) for r in added[:10]) + more))
    fresh = {n["account"] for n in ok if n.get("kind") == "card"}
    dues = [c for c in cards(now) if c["account"] in fresh and not c["stale"]]
    if dues:
        blocks.append(agent.b_section("*Credit cards*\n" + "\n".join(card_line(c, now) for c in dues)))
    if bad:
        blocks.append(agent.b_section("*:warning: Couldn't use*\n" + "\n".join(
            f"• {agent.slack_escape(n['file'])}: {agent.slack_escape(n['check'][:200])}" for n in bad)))
    blocks.append(agent.b_context("Card payments, 0% offers and card fees get reminders. "
                                  "Everything is on the Money page in Sahayak."))
    return {"text": text, "blocks": blocks}


STOP = {"my", "the", "a", "an", "is", "on", "for", "do", "i", "what", "how", "much", "when", "are", "all", "me",
        "show", "list", "spend", "spent", "pay", "paying", "due", "bill", "bills", "payment", "payments", "cost",
        "costs", "does", "did", "last", "month", "this", "per", "and", "of", "in", "to", "regular", "have"}


def answer(query, now):
    """Narada's reply to a money question. Plain code over the statements: nothing is made up."""
    o = overview(now)
    if not db().execute("SELECT 1 FROM statements WHERE ok=1").fetchone():
        return f"I haven't read any statements yet. Put your statement PDFs in {folder()} and I'll pick them up."
    words = [w.rstrip("s") for w in re.findall(r"[a-z0-9]+", query.lower()) if w not in STOP and len(w) > 1]
    hit = lambda text: words and any(w in text.lower() for w in words)
    regs = [r for r in o["regular"] if hit(f"{r['name']} {r['category']} {r['account']}")]
    cs = [c for c in o["cards"] if hit(f"{c['account']} card credit")]
    lines = []
    if cs:
        lines += [card_line(c, now) for c in cs]
    if regs:
        lines += [regular_line(r, now) for r in regs[:15]]
        total = sum(r["per_month"] for r in regs)
        lines.append(f"_That's about {money_text(total)} a month, {money_text(total * 12)} a year._")
    cats, _ = spending(now)
    for c in cats:
        if hit(c["category"]):
            lines.append(f"{c['emoji']} *{c['category']}*: {money_text(c['last'])} last month, "
                         f"{money_text(c['avg'])} a month on average.")
    if lines:
        return "\n".join(lines)
    head = f"I couldn't find “{agent.slack_escape(query)}” in your statements. " if words else ""
    sums = [f"{(rs[0]['emoji'])} {cat}: {money_text(sum(r['per_month'] for r in rs))}/month"
            for cat, rs in o["by_cat"].items()]
    nxt = [f"• {x['date']:%a %d %b} {agent.slack_escape(x['name'])} {money_text(x['amount'])}" for x in o["coming"][:8]]
    return (f"{head}*Regular payments: {money_text(o['per_month'])} a month* ({money_text(o['per_year'])} a year)\n"
            + "\n".join(sums) + "\n\n*Coming up*\n" + ("\n".join(nxt) or "Nothing in the next 30 days.") + "\n\n"
            + "\n".join(card_line(c, now) for c in o["cards"]))


# ---------- the Money page: insights and data to explore ----------

def short(account):
    return account.replace("HSBC current account", "HSBC").replace("Tesco Clubcard card", "Tesco").replace(" card", "")


def transactions(now, months=12):
    """Every transaction from the last `months` months, newest first, for the explorer on the Money page."""
    start = (now.date().replace(day=1) - relativedelta(months=months)).isoformat()
    p = prefs()
    out = []
    for r in db().execute("SELECT date, description, account, amount FROM txns WHERE date>=? ORDER BY date DESC, id",
                          (start,)):
        name = payee(r["description"])
        hide = is_private(name, p)
        out.append({"d": r["date"], "n": nice(name, p), "p": masked(name) if hide else name,
                    "r": masked(name) if hide else r["description"],
                    "x": hide, "a": short(r["account"]),
                    "c": category(name, r["amount"], p), "v": r["amount"]})
    return out


def top_payees(txns, n=10):
    totals, payees = defaultdict(lambda: [0.0, 0, ""]), {}
    for t in txns:
        if t["v"] > 0 and t["c"] not in NOT_SPENDING:
            x = totals[t["n"]]
            x[0] += t["v"]
            x[1] += 1
            x[2] = t["c"]
            payees[t["n"]] = t["p"]  # already masked for private payees
    return sorted(({"name": k, "payee": payees[k], "total": round(v[0], 2), "count": v[1], "category": v[2]}
                   for k, v in totals.items()),
                  key=lambda r: -r["total"])[:n]


def cash(now):
    """The current account balance on its latest statement, or None."""
    r = db().execute("SELECT meta FROM statements WHERE kind='current' AND ok=1 ORDER BY end DESC LIMIT 1").fetchone()
    return json.loads(r["meta"] or "{}").get("balance") if r else None


def renewals(now, o):
    """Yearly payments, 0% offers ending and card fees in the next 12 months, by date."""
    until = now.date() + relativedelta(years=1)
    out = [{"date": r["next"], "name": r["name"], "amount": r["amount"], "what": r["category"], "guessed": r["guessed"]}
           for r in o["regular"] if r["cadence"] == "yearly" and r["next"] <= until]
    for c in o["cards"]:
        if c["fee_date"] and now.date() <= c["fee_date"] <= until:
            out.append({"date": c["fee_date"], "name": f"{c['account']} annual fee", "amount": None, "what": "Card fee",
                        "guessed": False})
        for p in c["promos"]:
            if now.date() <= p["ends"] <= until:
                out.append({"date": p["ends"], "name": f"{c['account']}: {p['name']} ends", "amount": p["balance"],
                            "what": "0% offer ending", "guessed": False})
    return sorted(out, key=lambda x: x["date"])


def insights(now, o, cats, monthly, txns):
    """What stands out, most important first. Each: tone (bad | warn | good | info), icon, title, detail, link."""
    out = []
    add = lambda tone, icon, title, detail, link="": out.append(
        {"tone": tone, "icon": icon, "title": title, "detail": detail, "link": link})
    months = list(monthly.values())
    avg_in = statistics.mean(m["in"] for m in months) if months else 0
    avg_out = statistics.mean(m["out"] for m in months) if months else 0
    have = cash(now)

    for c in o["cards"]:
        rest = (c["balance"] or 0) - (c["debit"] or 0)
        if c["debit"] is not None and rest > 1:
            detail = f"Only {money_text(c['debit'])} of {money_text(c['balance'])} goes out by Direct Debit; " \
                     f"{money_text(rest)} stays on the card."
            if c["est_interest"]:
                detail += f" The bank estimates {money_text(c['est_interest'])} interest next month " \
                          f"(about {money_text(c['est_interest'] * 12)} a year)."
            if have and have > c["balance"]:
                detail += f" Your HSBC account had {money_text(have)} at its last statement."
            add("bad", "💳", f"{c['account']}: paying only the minimum", detail, "#cards")

    interest = sum(t["v"] for t in txns if t["c"] == "Fees & interest" and "INTEREST" in t["r"].upper() and t["v"] > 0)
    fees = sum(t["v"] for t in txns if t["c"] == "Fees & interest" and "INTEREST" not in t["r"].upper() and t["v"] > 0)
    if interest + fees >= 10:
        add("warn", "🧾", f"{money_text(interest + fees)} paid in interest and fees in 12 months",
            f"{money_text(interest)} card interest and {money_text(fees)} fees, mostly for spending in other currencies.",
            "explore:Fees & interest")

    for r in o["regular"]:
        if r["previous"] and r["amount"] > r["previous"]:
            per_year = (r["amount"] - r["previous"]) * CADENCES[r["cadence"]][3] * 12
            add("warn", "📈", f"{r['name']} went up", f"{money_text(r['previous'])} → {money_text(r['amount'])}, "
                f"about {money_text(per_year)} more a year.", "#regular")

    soon = [x for x in renewals(now, o) if (x["date"] - now.date()).days <= 60]
    for x in soon:
        add("info", "🔔", f"{x['name']} renews {fmt(x['date'], now)}",
            (f"Last time {money_text(x['amount'])}. " if x["amount"] else "") +
            "A good moment to compare prices before it renews.", "#renewals")

    for c in cats:
        if c["category"] in EVERYDAY | {"Other", "Gym & leisure"} and c["avg"] >= 30 and c["last"] > c["avg"] * 1.3 and c["last"] - c["avg"] >= 50:
            add("warn", "📊", f"{c['category']} up last month",
                f"{money_text(c['last'])} against {money_text(c['avg'])} a month on average.", f"explore:{c['category']}")

    if avg_in:
        share = o["per_month"] / avg_in
        add("info", "🏠", f"Regular payments take {share:.0%} of what comes in",
            f"{money_text(o['per_month'])} a month of about {money_text(avg_in)} coming in, "
            f"leaving about {money_text(avg_in - o['per_month'])} for everything else.", "#regular")
        saved = avg_in - avg_out
        add("good" if saved > 0 else "bad", "💰" if saved > 0 else "⚠️",
            f"{'You kept' if saved > 0 else 'You spent'} about {money_text(abs(saved))} a month "
            f"{'more than you spent' if saved > 0 else 'more than came in'}",
            f"Over the last {len(months)} months: {money_text(avg_in)} in, {money_text(avg_out)} out on average "
            "(card repayments and transfers between your own accounts left out).", "#cashflow")

    subs = [r for r in o["regular"] if r["category"] == "Subscriptions"]
    if subs:
        total = sum(r["per_month"] for r in subs) * 12
        add("info", "🔁", f"{len(subs)} subscriptions cost {money_text(total)} a year",
            "Biggest: " + ", ".join(f"{r['name']} {money_text(r['per_month'] * 12)}"
                                    for r in sorted(subs, key=lambda r: -r["per_month"])[:3]) + ".", "#regular")
    return out
