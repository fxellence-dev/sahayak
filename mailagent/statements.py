"""Reads bank and credit card statement PDFs into transactions. Pure parsing: no database, no network.

Supported: HSBC UK current account, American Express UK, Tesco Bank credit card, MBNA credit card.
Every statement is checked against its own totals, so a layout change shows up as a failed check, not wrong data.
Amounts: positive = money out (spending, a payment), negative = money in (salary, refund, a card repayment).
Only the last 4 digits of account and card numbers are kept.
"""
import itertools
import re
from datetime import date, datetime

from pypdf import PdfReader

MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
MONEY = r"\d{1,3}(?:,\d{3})*\.\d\d|\.\d\d"


def money(s):
    return float(s.replace("£", "").replace(",", "").replace(" ", ""))


def text_of(path):
    import logging
    logging.getLogger("pypdf").setLevel(logging.ERROR)  # Tesco's fonts make pypdf print harmless warnings
    return "\n".join(p.extract_text(extraction_mode="layout") for p in PdfReader(path).pages)


def fields_of(line):
    return [f for f in re.split(r"\s{2,}", line.strip()) if f]


def day(d, m, y):
    return date(int(y), MONTHS[m[:3].lower()], int(d))


def in_period(d, m, end):
    """A day-month without a year, in a statement period ending `end`: last year if it would be after the end."""
    x = day(d, m, end.year)
    return x.replace(year=end.year - 1) if x > end else x


def find(pattern, text, flags=re.S):
    m = re.search(pattern, text, flags)
    return m.groups() if m else None


def direct_debit(text):
    """The amount the card will collect by Direct Debit ("We'll take your Direct Debit of £92.10"), or None
    when there is none (paid by hand, e.g. Amex here)."""
    m = find(r"[Dd]irect [Dd]ebit of £\s?([\d,]+\.\d\d)", text)
    return money(m[0]) if m else None


def card_extras(text):
    """Credit limit, and the bank's own estimate of next month's interest if you only pay the minimum."""
    limit = find(r"(?:Total Credit Limit|Your credit limit)\s+£\s?([\d,]+)", text)
    est = find(r"estimated interest[^£]{0,80}?£\s?([\d,]+\.\d\d)", text)
    return {"limit": money(limit[0]) if limit else None, "est_interest": money(est[0]) if est else None}


def check(label, got, expected):
    ok = abs(got - expected) < 0.005
    return ok, f"{label} £{got:,.2f}" + ("" if ok else f" ≠ statement £{expected:,.2f}")


# ---------- HSBC current account ----------

HSBC_IN = {"CR", "BGC"}  # always money in; any other code is out unless the running balance says otherwise


def hsbc(text):
    start, end = find(r"(\d{1,2} \w+)(?: \d{4})? to (\d{1,2} \w+ \d{4})", text)
    end = datetime.strptime(end, "%d %B %Y").date()
    start = in_period(*start.split(), end)
    acct = find(r"\d{2}-\d{2}-\d{2}\s+\d{4}(\d{4})", text)
    txns, group, cur, when, bal = [], [], None, None, None
    for line in text.splitlines():
        f = fields_of(line)
        if not f:
            continue
        if re.fullmatch(r"\d{2} [A-Z][a-z]{2} \d{2}", f[0]):
            d, m, y = f.pop(0).split()
            when = day(d, m, "20" + y)
            if not f:
                continue
        if "BALANCE" in f[0]:
            if bal is None and "BROUGHT" in f[0]:
                bal = money(next(x.rstrip(".") for x in f if re.fullmatch(MONEY, x.rstrip("."))))
            cur = None
            continue
        if when and len(f) >= 2 and re.fullmatch(r"\)\)\)|[A-Z]{2,3}", f[0]):
            cur, rest = {"date": when, "type": f[0], "parts": [f[1]]}, f[2:]
        elif cur:
            rest = f
            if not re.fullmatch(MONEY, rest[0]):
                cur["parts"].append(rest.pop(0))
        else:
            continue
        amounts = [money(x) for x in rest if re.fullmatch(MONEY, x)]
        if not amounts:
            continue
        cur["amount"] = amounts[0] * (-1 if cur["type"] in HSBC_IN else 1)
        txns.append(cur)
        group.append(cur)
        cur = None
        if len(amounts) > 1:  # a running balance: the day's money in and out must add up to it
            fix_signs(group, round(bal - amounts[1], 2))
            bal, group = amounts[1], []
    for t in txns:
        p = t.pop("parts")
        if p[0].startswith("INT'L") and len(p) > 1:  # "INT'L 0000079646", then the merchant
            p = p[1:]
        # Card payments: merchant, then town (dropped). Debits and transfers: payee, then reference (kept: "Rent").
        t["description"] = (p[0] if t["type"] in (")))", "VIS", "ATM") else " ".join(p)).strip()
    pin, pout = (money(find(k + r"\s+£([\d,]+\.\d\d)", text)[0]) for k in (r"Payments\s+In", r"Payments\s+Out"))
    ok1, m1 = check("in", -sum(t["amount"] for t in txns if t["amount"] < 0), pin)
    ok2, m2 = check("out", sum(t["amount"] for t in txns if t["amount"] > 0), pout)
    return {"bank": "HSBC", "kind": "current", "account": f"HSBC current account ••{acct[0] if acct else '?'}",
            "start": start, "end": end, "txns": txns, "ok": ok1 and ok2, "check": f"{m1}, {m2}",
            "balance": bal}


def fix_signs(group, net_out):
    """The statement has no in/out column we can read reliably, but each balance line says what the net was.
    Flips the fewest transactions (refunds, incoming transfers) to make the group add up."""
    total = sum(t["amount"] for t in group)
    if abs(total - net_out) < 0.005:
        return
    for k in range(1, min(len(group), 6) + 1):
        for combo in itertools.combinations(group, k):
            if abs(total - 2 * sum(t["amount"] for t in combo) - net_out) < 0.005:
                for t in combo:
                    t["amount"] = -t["amount"]
                return
    # left as is: the statement totals check will fail and say so


# ---------- credit cards ----------

def amex(text):
    end = datetime.strptime(find(r"Statement Period\s+From\s+\d{1,2} \w+ to (\d{1,2} \w+ \d{4})", text)[0],
                            "%d %B %Y").date()
    start = in_period(*find(r"Statement Period\s+From\s+(\d{1,2}) (\w+)", text), end)
    txns = []
    for line in text.splitlines():
        f = fields_of(line)
        if f == ["CR"] and txns:
            txns[-1]["amount"] = -abs(txns[-1]["amount"])
            continue
        if len(f) >= 4 and re.fullmatch(r"[A-Z][a-z]{2} \d{1,2}", f[0]) and re.fullmatch(r"[A-Z][a-z]{2} \d{1,2}", f[1]) \
                and re.fullmatch(MONEY, f[-1]):
            m, d = f[0].split()
            # merchant only: the town and the foreign-currency amount are dropped
            txns.append({"date": in_period(d, m, end), "type": "", "description": f[2], "amount": money(f[-1])})
    nums = find(r"Previous Closing Balance.*?\n\s*£([\d,]+\.\d\d).*?£([\d,]+\.\d\d)\s+£([\d,]+\.\d\d).*?([\d,]+\.\d\d)", text)
    prev, credits, charges, closing = (money(x) for x in nums)
    ok1, m1 = check("credits", -sum(t["amount"] for t in txns if t["amount"] < 0), credits)
    ok2, m2 = check("charges", sum(t["amount"] for t in txns if t["amount"] > 0), charges)
    due = find(r"reaches us by (\d{2}/\d{2}/\d{4})", text)
    fee = find(r"Next Cardmembership Fee Date\s+(\d{2}/\d{2}/\d{4})", text)
    last4 = find(r"xxxx-xxxxxx-\d(\d{4})", text)
    return {"bank": "American Express", "kind": "card", "account": f"Amex ••{last4[0] if last4 else '?'}",
            "start": start, "end": end, "txns": txns, "ok": ok1 and ok2, "check": f"{m1}, {m2}",
            "balance": closing, "minimum": None, "debit": direct_debit(text), **card_extras(text),
            "due": datetime.strptime(due[0], "%d/%m/%Y").date() if due else None,
            "fee_date": datetime.strptime(fee[0], "%d/%m/%Y").date() if fee else None, "promos": []}


def tesco(text):
    s, e = find(r"(\d{1,2} [A-Z][a-z]+)(?: \d{4})? - (\d{1,2} [A-Z][a-z]+ \d{4})", text)
    end = datetime.strptime(e, "%d %B %Y").date()
    start = in_period(*s.split(), end)
    txns, pending = [], None
    for line in text.splitlines():
        f = fields_of(line)
        if not f:
            continue
        amt = re.fullmatch(r"(-?)£\s?(" + MONEY + r")(\s*CR)?", f[-1])
        if len(f) >= 3 and re.fullmatch(r"\d{2} [A-Z]{3}", f[0]) and re.fullmatch(r"\d{2} [A-Z]{3}", f[1]):
            # merchant without its reference number (its own column, or run into the name); the town is dropped
            desc = f[3] if re.fullmatch(r"\d{6,}", f[2]) and len(f) > 3 and not amt or \
                re.fullmatch(r"\d{6,}", f[2]) and len(f) > 4 else re.sub(r"^\d{6,}\s+", "", f[2])
            t = {"date": in_period(*f[0].split(), end), "type": "", "description": desc, "amount": None}
            txns.append(t)
            pending = None if amt else t
        elif amt and pending:  # the amount sits on the next line, after the exchange rate
            t, pending = pending, None
        elif amt and "FEE" in f[0] and txns:
            t = {"date": txns[-1]["date"], "type": "FEE", "description": f[0], "amount": None}
            txns.append(t)
        else:
            continue
        if amt:
            t["amount"] = money(amt.group(2)) * (-1 if amt.group(1) or amt.group(3) else 1)
    txns = [t for t in txns if t["amount"] is not None]
    prev, new = (money(x) for x in find(r"Previous balance\s+£\s?([\d,]+\.\d\d).*?New balance\s+£\s?([\d,]+\.\d\d)", text))
    ok, msg = check("previous balance + transactions", prev + sum(t["amount"] for t in txns), new)
    due = find(r"Payment due\s+(\d{1,2} \w+ \d{4})", text)
    minimum = find(r"Minimum payment\s+£\s?([\d,]+\.\d\d)", text)
    last4 = find(r"MasterCard number\s+\d{4} \d{4} \d{4} (\d{4})", text)
    return {"bank": "Tesco Bank", "kind": "card", "account": f"Tesco Clubcard card ••{last4[0] if last4 else '?'}",
            "start": start, "end": end, "txns": txns, "ok": ok, "check": msg, "balance": new,
            "minimum": money(minimum[0]) if minimum else None, "debit": direct_debit(text), **card_extras(text),
            "due": datetime.strptime(due[0], "%d %B %Y").date() if due else None, "fee_date": None, "promos": []}


def mbna(text):
    end = datetime.strptime(find(r"Your credit card statement.*?(\d{1,2} \w+ \d{4})", text)[0], "%d %B %Y").date()
    txns = []
    for line in text.splitlines():
        f = fields_of(line)
        if f and re.fullmatch(r"\d{4}", f[0]):  # card ending
            f = f[1:]
        if len(f) >= 2 and f[-1] == "CR":  # "120.00   CR": the CR is its own column
            f = f[:-2] + [f[-2] + " CR"]
        if len(f) >= 2 and re.match(r"\d{1,2} [A-Z]+\s{2,}\S", f[1]):  # entry date run into the description
            f = [f[0], *re.split(r"(?<=[A-Z])\s{2,}", f[1], maxsplit=1), *f[2:]]
        if len(f) >= 3 and re.fullmatch(r"\d{1,2} [A-Z]+", f[0]) and re.fullmatch(r"\d{1,2} [A-Z]+", f[1]):
            amt = re.fullmatch(r"(" + MONEY + r")(\s+CR)?", f[-1])
            if amt:
                desc = f[2]  # merchant; the town and country code are dropped
                txns.append({"date": in_period(*f[0].split(), end), "type": "", "description": desc,
                             "amount": money(amt.group(1)) * (-1 if amt.group(2) else 1)})
    prev = money(find(r"BALANCE FROM PREVIOUS STATEMENT\s+([\d,]+\.\d\d)", text)[0])
    new = money(find(r"Your new balance\s+£([\d,]+\.\d\d)", text)[0])
    ok, msg = check("previous balance + transactions", prev + sum(t["amount"] for t in txns), new)
    start = min((t["date"] for t in txns), default=end)
    due = find(r"To reach your account by\s+(\d{1,2} \w+ \d{4})", text)
    minimum = find(r"Minimum payment due\s+£([\d,]+\.\d\d)", text)
    promos = []
    table = find(r"Breakdown of balance(.*?)We work out interest", text)
    for line in (table[0] if table else "").splitlines():
        f = fields_of(line)
        if len(f) >= 6 and re.fullmatch(r"\d{2}/\d{2}/\d{2,4}", f[-1]):  # a promotional balance with an end date
            fmt = "%d/%m/%Y" if len(f[-1]) == 10 else "%d/%m/%y"
            promos.append({"name": f[0], "rate": f[1], "balance": money(f[3]),
                           "ends": datetime.strptime(f[-1], fmt).date()})
    last4 = find(r"[Cc]ard number\s+\d{4} \d\d\*\* \*{4} (\d{4})", text)
    return {"bank": "MBNA", "kind": "card", "account": f"MBNA card ••{last4[0] if last4 else '?'}",
            "start": start, "end": end, "txns": txns, "ok": ok, "check": msg, "balance": new,
            "minimum": money(minimum[0]) if minimum else None, "debit": direct_debit(text), **card_extras(text),
            "due": datetime.strptime(due[0], "%d %B %Y").date() if due else None, "fee_date": None, "promos": promos}


BANKS = [("Your Statement", "hsbc.co.uk", hsbc), ("American Express", "Statement of Account", amex),
         ("Tesco", "CLUBCARD Credit Card", tesco), ("MBNA", "Your credit card statement", mbna)]


def parse(path):
    """The statement as a dict (see hsbc() and the card readers). Raises ValueError for an unknown layout."""
    text = text_of(path)
    for a, b, reader in BANKS:
        if a in text and b in text:
            try:
                return reader(text)
            except (TypeError, ValueError, StopIteration) as e:  # an expected line was missing
                raise ValueError(f"looks like {reader.__name__.upper()} but couldn't be read: {e}") from e
    raise ValueError("not a statement layout I know (HSBC current account, Amex, Tesco Bank, MBNA)")
