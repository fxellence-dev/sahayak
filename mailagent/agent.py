"""Pipeline: fetch new mail over IMAP -> one LLM call per email -> Slack alert or daily digest."""
import email
import email.policy
import email.utils
import html
import imaplib
import json
import re
import ssl
import threading
import time
from urllib.parse import quote
from collections import Counter, deque
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import certifi
import httpx
import litellm

from .db import db, get_secret, get_settings, set_setting, update_account

litellm.suppress_debug_info = True

MAX_BODY_CHARS = 12000
SLACK_MAX_BLOCKS = 50
SLACK_PREFIX = "https://hooks.slack.com/"
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
OLLAMA_LOG = Path.home() / ".ollama" / "logs" / "server.log"
SSL_CTX = ssl.create_default_context(cafile=certifi.where())

_lock = threading.Lock()
# What the dashboard's live panel shows: epoch seconds for upcoming work, and the run in progress.
live = {"next_check": None, "next_bundle": None, "current": None}


def _now():
    return datetime.now().isoformat(timespec="seconds")


def is_running():
    return _lock.locked()


class Run:
    """One row in `runs`, plus its log lines."""

    def __init__(self, trigger):
        self.lines, self.status, self.fetched, self.processed = [], "ok", 0, 0
        self.id = db().execute("INSERT INTO runs(started, trigger) VALUES(?, ?)", (_now(), trigger)).lastrowid

    def log(self, msg):
        line = f"{datetime.now():%H:%M:%S} {msg}"
        self.lines.append(line)
        print(f"[run {self.id}] {line}", flush=True)

    def fail(self, exc, where=""):
        self.status = "error"
        self.log(f"ERROR {where}{type(exc).__name__}: {exc}")

    def finish(self):
        db().execute(
            "UPDATE runs SET finished=?, status=?, fetched=?, processed=?, log=? WHERE id=?",
            (_now(), self.status, self.fetched, self.processed, "\n".join(self.lines), self.id),
        )


# ---------- email ----------

def imap_quote(name):
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


@contextmanager
def open_mailbox(acct, password=None):
    """Yields (imap, message_count) with the mailbox opened read-only, so nothing is marked as read."""
    password = password or get_secret(f"imap_password:{acct.get('id')}")
    if not (acct["imap_user"] and password):
        raise RuntimeError(f"No password saved for {acct['imap_user'] or 'this account'} (Accounts page)")
    imap = imaplib.IMAP4_SSL(acct["imap_host"], ssl_context=SSL_CTX, timeout=60)
    try:
        imap.login(acct["imap_user"], password)
        typ, data = imap.select(imap_quote(acct["mailbox"]), readonly=True)
        if typ != "OK":
            raise RuntimeError(f"Cannot open folder {acct['mailbox']!r}: {data}")
        yield imap, int(data[0])
    finally:
        try:
            imap.logout()
        except Exception:
            pass


def html_to_text(text):
    text = re.sub(r"(?is)<(script|style|head).*?</\1>", " ", text)
    text = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>", "\n", text)
    return html.unescape(re.sub(r"<[^>]+>", " ", text))


def body_text(msg):
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    try:
        text = part.get_content()
    except Exception:  # unknown charset etc.
        text = part.get_payload(decode=True).decode("utf-8", "replace")
    if part.get_content_type() == "text/html":
        text = html_to_text(text)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


def parse_message(uid, raw, account=None):
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    return {
        "uid": uid,
        "account": account,
        "msgid": str(msg.get("Message-ID") or f"uid:{uid}").strip(),
        "sender": str(msg.get("From", "")),
        "subject": str(msg.get("Subject", "")),
        "received": str(msg.get("Date", "")),
        "reply_to": str(msg.get("Reply-To", "")),
        "body": body_text(msg),
    }


def fetch_new(s, acct, log):
    with open_mailbox(acct) as (imap, _):
        validity = int(imap.response("UIDVALIDITY")[1][0])
        last = acct.get("_last_uid", 0) if acct.get("_uidvalidity") == validity else 0
        if last:
            typ, data = imap.uid("search", None, f"UID {last + 1}:*")
        else:
            since = date.today() - timedelta(days=s["first_run_days"])
            typ, data = imap.uid("search", None, "SINCE", f"{since.day}-{MONTHS[since.month - 1]}-{since.year}")
        if typ != "OK":
            raise RuntimeError(f"IMAP search failed: {data}")
        # "UID n:*" always returns the newest message even when it is older than n, hence the filter.
        uids = sorted(u for u in map(int, data[0].split()) if u > last)
        if len(uids) > s["max_per_run"]:
            # shortcut: a backlog bigger than max_per_run skips the older mail; raise max_per_run if that matters.
            log(f"{len(uids)} new messages; processing the newest {s['max_per_run']}, skipping older ones")
            uids = uids[-s["max_per_run"]:]
        update_account(acct["id"], _uidvalidity=validity)
        msgs = []
        for uid in uids:
            typ, data = imap.uid("fetch", str(uid), "(BODY.PEEK[])")
            raw = next((part[1] for part in data if isinstance(part, tuple)), None)
            if typ == "OK" and raw:
                msgs.append(parse_message(uid, raw, acct["id"]))
            else:
                log(f"could not fetch UID {uid}: {data}")
    return msgs


# ---------- models ----------

def complete(s, model, messages, api_key=None):
    """One chat call through LiteLLM. The model string picks the provider: ollama_chat/…, anthropic/…, openai/…"""
    kw = {"timeout": 300}
    if model.startswith("ollama"):
        kw.update(api_base=s["ollama_base"], num_ctx=s["ollama_num_ctx"], think=s["ollama_think"])
    elif model.startswith("anthropic/"):
        kw["api_key"] = api_key or get_secret("anthropic_api_key")
    elif model.startswith("openai/"):
        kw["api_key"] = api_key or get_secret("openai_api_key")
    resp = litellm.completion(model=model, messages=messages, **kw)
    usage = getattr(resp, "usage", None)
    return resp.choices[0].message.content or "", getattr(usage, "total_tokens", None)


# Added after the user's (editable) prompt so bills, renewals and appointments are always picked out of email.
TRACK_PROMPT = """

Also put "track" in the same JSON object: null for most emails, or an object when the email is one of these:
bill = a statement or invoice with an amount to pay by a date (credit card statement, utility, phone, tax);
renewal = insurance, MOT, licence, membership or subscription renewing or expiring on a date;
appointment = a confirmed booking at a set time (doctor, dentist, garage, haircut, travel);
paid = confirms a payment was received or a renewal has completed.
Never for marketing, offers, newsletters or "your statement is ready" emails without a due date and amount.
"track": {"kind": "bill | renewal | appointment | paid",
 "provider": "the company, short: 'HSBC', 'Aviva', 'British Gas'",
 "title": "short name: 'HSBC credit card', 'Car insurance', 'Dentist'",
 "due": "YYYY-MM-DD, or YYYY-MM-DD HH:MM for appointments; empty if the email gives no date",
 "amount": "amount due with its currency symbol, e.g. '£412.50', or empty"}"""
TRACK_KINDS = ("bill", "renewal", "appointment", "paid")

TYPES = {  # key -> (label, Slack emoji); stored in emails.category
    "urgent": ("Urgent", ":red_circle:"),
    "action": ("Take action", ":large_orange_circle:"),
    "info": ("Information", ":large_blue_circle:"),
    "promo": ("Promotional", ":large_purple_circle:"),
}


def email_type(row):
    """The row's type; falls back to priority for rows from before types existed or a model that skipped it."""
    if row["category"] in TYPES:
        return row["category"]
    p = row["priority"] or 3
    if p >= 5:
        return "urgent"
    if p >= 4 or json.loads(row["actions"] or "[]"):
        return "action"
    return "promo" if p <= 1 else "info"


def parse_result(text):
    """Pulls the JSON object out of a model reply and normalizes it."""
    text = re.sub(r"(?s)<think>.*?</think>", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise ValueError(f"model returned no JSON: {text[:200]!r}")
    d = json.loads(text[start:end + 1])
    if not isinstance(d, dict):
        raise ValueError("model returned JSON that is not an object")

    def strings(v):
        return [str(x).strip() for x in v if str(x).strip()] if isinstance(v, list) else []

    try:
        priority = int(d.get("priority", 3))
    except (TypeError, ValueError):
        priority = 3
    priority, actions = min(5, max(1, priority)), strings(d.get("actions"))
    kind = str(d.get("type") or "").strip().lower()
    return {
        "priority": priority,
        "category": email_type({"category": kind, "priority": priority, "actions": json.dumps(actions)}),
        "summary": str(d.get("summary") or "").strip(),
        "actions": actions,
        "replies": strings(d.get("replies")),
        "track": parse_track(d.get("track")),
    }


def parse_track(t):
    """The model's "track" object, cleaned; None unless it names a known kind and a provider or title."""
    if not isinstance(t, dict) or t.get("kind") not in TRACK_KINDS:
        return None
    out = {k: str(t.get(k) or "").strip()[:limit] for k, limit in
           (("provider", 60), ("title", 120), ("due", 16), ("amount", 40))}
    if not (out["provider"] or out["title"]):
        return None
    out["provider"] = out["provider"] or out["title"]
    out["title"] = out["title"] or out["provider"]
    return {"kind": t["kind"], **out}


def analyze(s, m, log):
    system = s["prompt"].replace("{about_me}", s["about_me"].strip() or "the user") + TRACK_PROMPT
    body = m["body"][:MAX_BODY_CHARS].replace("</email>", "</ email>")
    user = f"From: {m['sender']}\nSubject: {m['subject']}\nDate: {m['received']}\n<email>\n{body}\n</email>"
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    models = [x for x in (s["model"], s["fallback_model"]) if x]
    for i, model in enumerate(models):
        try:
            text, tokens = complete(s, model, messages)
            return parse_result(text), model, tokens
        except Exception as e:
            if i == len(models) - 1:
                raise
            log(f"  {model} failed ({type(e).__name__}: {e}); trying {models[i + 1]}")
    raise RuntimeError("no model configured")


# ---------- Slack ----------

def slack_escape(text):
    # Stops email text from producing @channel pings or fake links in Slack.
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def sender_name(sender):
    name, addr = email.utils.parseaddr(sender or "")
    return name or addr or "unknown sender"


def slack_post(text, url=None, blocks=None):
    """Posts to the webhook. `text` is the notification preview; `blocks` (Block Kit) is what the message shows."""
    url = url or get_secret("slack_webhook")
    if not url.startswith(SLACK_PREFIX):
        raise RuntimeError("Slack webhook not set (Setup → Slack)")
    payload = {"text": text, **({"blocks": blocks} if blocks else {})}
    httpx.post(url, json=payload, timeout=15).raise_for_status()


def post_blocks(text, blocks):
    """Slack allows 50 blocks per message: longer layouts go out as consecutive messages."""
    for i in range(0, len(blocks), SLACK_MAX_BLOCKS):
        slack_post(text if i == 0 else f"{text} (continued)", blocks=blocks[i:i + SLACK_MAX_BLOCKS])


def _cut(text, limit=2900):
    return text if len(text) <= limit else text[:limit - 1] + "…"


def b_header(text):
    return {"type": "header", "text": {"type": "plain_text", "text": _cut(text, 150), "emoji": True}}


def b_section(md):
    return {"type": "section", "text": {"type": "mrkdwn", "text": _cut(md)}}


def b_context(*mds):
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": _cut(m, 1900)} for m in mds if m]}


B_DIVIDER = {"type": "divider"}


def received_label(e):
    """'Mon 08:16' in local time, from the Date header or, failing that, when the agent saw it."""
    try:
        dt = email.utils.parsedate_to_datetime(e["received"])
        return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone().strftime("%a %H:%M")
    except (TypeError, ValueError, IndexError):
        return (e["created"] or "")[11:16]


def open_link(e, accounts):
    """'<url|Open in Gmail>' for Gmail mailboxes; other providers have no stable link to one message."""
    acct = accounts.get(e["account"]) if "account" in e.keys() else None
    msgid = (e["msgid"] or "").strip("<>") if "msgid" in e.keys() else ""
    if not acct or acct["imap_host"] != "imap.gmail.com" or not msgid or msgid.startswith("uid:"):
        return ""
    url = f"https://mail.google.com/mail/u/{quote(acct['imap_user'])}/#search/{quote('rfc822msgid:' + msgid, safe='')}"
    return f"<{url}|Open in Gmail ↗>"


def _subject(e):
    return slack_escape(e["subject"] or "(no subject)")


def _from_line(e):
    name, addr = email.utils.parseaddr(e["sender"] or "")
    return f"*{slack_escape(name or addr or 'Unknown sender')}*" + (f"  {slack_escape(addr)}" if name and addr else "")


def alert_blocks(e, accounts):
    """One email as a card: what it is, who and when, gist, to-dos, ready replies."""
    label, emoji = TYPES[email_type(e)]
    mailbox = accounts.get(e["account"], {}).get("imap_user", "") if "account" in e.keys() else ""
    blocks = [
        b_section(f"{emoji} *{label.upper()}*  ·  priority {e['priority']}/5\n*{_subject(e)}*"),
        b_context(_from_line(e), f"🕒 {received_label(e)}", f"📥 {slack_escape(mailbox)}" if mailbox else "", open_link(e, accounts)),
        b_section(slack_escape(e["summary"]) or "_No summary._"),
    ]
    actions, replies = json.loads(e["actions"] or "[]"), json.loads(e["replies"] or "[]")
    if actions:
        blocks.append(b_section("*✅ What to do*\n" + "\n".join(f"☐  {slack_escape(a)}" for a in actions)))
    if replies:
        quoted = [f"*Option {i}*\n> " + slack_escape(r).replace("\n", "\n> ") for i, r in enumerate(replies, 1)]
        blocks.append(b_section("*✉️ Reply drafts*\n\n" + "\n\n".join(quoted)))
        who = slack_escape(sender_name(e["sender"]) or "this sender")
        blocks.append(b_context(f"💬 To send one, DM Narada: “reply to {who} with option 1” "
                                "(or say what to write). You approve it before it goes."))
    return blocks


def alert_text(e):
    label, emoji = TYPES[email_type(e)]
    return f"{emoji} {label}: {e['subject'] or '(no subject)'} — {sender_name(e['sender'])}"


def bundle_blocks(rows, accounts):
    blocks = [b_header(f"🔔 {len(rows)} email{'s' if len(rows) != 1 else ''} need your attention")]
    for e in rows:
        blocks += [B_DIVIDER] + alert_blocks(e, accounts)
    return blocks


def digest_blocks(rows, accounts, now=None):
    now = now or datetime.now()
    ok = [r for r in rows if not r["error"]]
    failed = [r for r in rows if r["error"]]
    groups = {k: [r for r in ok if email_type(r) == k] for k in TYPES}
    part = "Morning" if now.hour < 12 else "Afternoon" if now.hour < 17 else "Evening"
    counts = "   ".join(f"{TYPES[k][1]} {len(g)} {TYPES[k][0].lower()}" for k, g in groups.items() if g)
    blocks = [b_header(f"🗞️ {part} digest · {now:%a %d %b}"), b_context(f"*{len(rows)}* emails since the last digest", counts)]

    for k in ("urgent", "action"):  # each one on its own, with its to-dos
        g = groups[k]
        if not g:
            continue
        label, emoji = TYPES[k]
        blocks += [B_DIVIDER, b_section(f"{emoji} *{label}*  ({len(g)})")]
        for r in g[:12]:
            actions = json.loads(r["actions"] or "[]")
            todo = "".join(f"\n☐  {slack_escape(a)}" for a in actions)
            link = open_link(r, accounts)
            blocks.append(b_section(f"*{_subject(r)}*\n{_from_line(r)} · {received_label(r)}{'  ·  ' + link if link else ''}\n"
                                    f"{slack_escape(r['summary'])}{todo}"))
        if len(g) > 12:
            blocks.append(b_context(f"+ {len(g) - 12} more on the dashboard"))

    if groups["info"]:  # one line each, packed into as few blocks as possible
        label, emoji = TYPES["info"]
        blocks += [B_DIVIDER, b_section(f"{emoji} *{label}*  ({len(groups['info'])})")]
        lines = [f"• *{_subject(r)}* — {slack_escape(sender_name(r['sender']))}\n     _{slack_escape(r['summary'])}_" for r in groups["info"]]
        chunk = ""
        for line in lines:
            if len(chunk) + len(line) > 2800:
                blocks.append(b_section(chunk))
                chunk = ""
            chunk += line + "\n"
        if chunk:
            blocks.append(b_section(chunk))

    if groups["promo"]:  # by sender, not by subject: 38 sale emails are noise
        label, emoji = TYPES["promo"]
        by_sender = Counter(sender_name(r["sender"]) for r in groups["promo"])
        top = ", ".join(f"{slack_escape(n)} ({c})" if c > 1 else slack_escape(n) for n, c in by_sender.most_common(15))
        more = len(by_sender) - 15
        blocks += [B_DIVIDER, b_section(f"{emoji} *{label}*  ({len(groups['promo'])}) — nothing to do\n"
                                        f"From {top}{f' and {more} more' if more > 0 else ''}."),
                   b_context("Tip: on the dashboard, tick these and choose *Ignore sender*, or mute Promotional.")]

    if failed:
        blocks += [B_DIVIDER, b_section(f"⚠️ *Could not analyse {len(failed)}*\n" + "\n".join(f"• {_subject(r)}" for r in failed[:20]))]
    return blocks


def send_preview(url=None, digest_only=False):
    """Posts the next digest and one alert as they would look, marking nothing as sent. Returns what was shown."""
    accounts = {a["id"]: a for a in get_settings()["accounts"]}
    rows = db().execute("SELECT * FROM emails WHERE digested=0 AND alerted=0 AND alert_due=0 AND hidden=0 "
                        "ORDER BY priority DESC, id LIMIT 60").fetchall()
    if not rows:  # everything was just sent: show the layout with the latest emails instead
        rows = db().execute("SELECT * FROM emails WHERE hidden=0 ORDER BY id DESC LIMIT 40").fetchall()
    alert = db().execute("SELECT * FROM emails WHERE (alert_due=1 OR alerted=1) AND hidden=0 ORDER BY id DESC LIMIT 1").fetchone() \
        or db().execute("SELECT * FROM emails WHERE hidden=0 AND error IS NULL ORDER BY priority DESC, id DESC LIMIT 1").fetchone()
    note = b_context("👀 *Preview* of how alerts and digests look. Nothing was marked as sent.")
    if alert and not digest_only:
        slack_post("Preview: " + alert_text(alert), url, [note] + alert_blocks(alert, accounts))
    if rows:
        blocks = digest_blocks(rows, accounts)
        for i in range(0, len(blocks), SLACK_MAX_BLOCKS - 1):
            slack_post("Preview: " + digest_text(rows), url, [note] + blocks[i:i + SLACK_MAX_BLOCKS - 1])
    return (1 if alert else 0), len(rows)


def digest_text(rows):
    return f"🗞️ Email digest: {len(rows)} emails"


# ---------- runs ----------

RULE_FIELDS = {"from": "From", "subject": "Subject", "body": "Body", "any": "Anywhere"}
RULE_ACTIONS = {
    "alert": "Always send an instant alert",
    "digest": "Never alert, digest only",
    "skip": "Ignore: no AI, hidden, never sent to Slack",
    "local": "Keep private: use the local model",
}


def term_pattern(word):
    """Whole-word match, so 'SBI' does not fire on 'lesbian' and 'ICICI' not inside longer words.
    Terms starting or ending with a symbol (like '@bank.com') match right up to that symbol."""
    left = r"(?<!\w)" if word[0].isalnum() else ""
    right = r"(?!\w)" if word[-1].isalnum() else ""
    return re.compile(left + re.escape(word) + right, re.IGNORECASE)


def match_rules(rules, m):
    """Enabled rules where any of their comma-separated terms appears as a whole word in the chosen field."""
    texts = {"from": m["sender"], "subject": m["subject"], "body": m["body"]}
    texts["any"] = "\n".join(texts.values())
    hits = []
    for r in rules:
        words = [w.strip() for w in r["contains"].split(",") if w.strip()]
        if r.get("enabled", True) and any(term_pattern(w).search(texts[r["field"]]) for w in words):
            hits.append(r)
    return hits


def _save_email(m, run, result, model=None, latency=None, tokens=None, error=None, hidden=0):
    # Hidden mail is also marked digested so it never reaches Slack.
    return db().execute(
        """INSERT INTO emails(msgid, run_id, received, sender, subject, priority, category, summary, actions, replies,
                              model, latency_ms, tokens, error, digested, hidden, account, track, reply_to, created)
           VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (m["msgid"], run.id, m["received"], m["sender"], m["subject"], result.get("priority"), result.get("category"),
         result.get("summary"), json.dumps(result.get("actions", [])), json.dumps(result.get("replies", [])),
         model, latency, tokens, error, hidden, hidden, m.get("account"),
         json.dumps(result["track"]) if result.get("track") else None, m.get("reply_to") or None, _now()),
    ).lastrowid


def process(s, m, run):
    if db().execute("SELECT 1 FROM emails WHERE msgid=?", (m["msgid"],)).fetchone():
        run.log(f"skip, already processed: {m['subject'][:60]}")
        return False
    hits = match_rules(s["rules"], m)
    acts = {r["action"] for r in hits}
    if hits:
        run.log(f"rules matched for '{m['subject'][:60]}': {', '.join(r['name'] for r in hits)}")
    if "skip" in acts:
        names = ", ".join(r["name"] for r in hits if r["action"] == "skip")
        _save_email(m, run, {"priority": 1, "category": "promo", "summary": f"Ignored by rule: {names}"}, hidden=1)
        return True
    if "local" in acts:
        s = {**s, "model": s["local_model"], "fallback_model": ""}
    t0 = time.monotonic()
    result, model, tokens, error = {}, None, None, None
    try:
        result, model, tokens = analyze(s, m, run.log)
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
    latency = int((time.monotonic() - t0) * 1000)
    eid = _save_email(m, run, result, model, latency, tokens, error)
    if error:
        run.log(f"FAILED {m['subject'][:60]}: {error}")
        return True
    run.log(f"{result['category']} P{result['priority']} {m['subject'][:60]} ({model}, {latency} ms)")
    if result["category"] in s["muted_types"] and "alert" not in acts:
        db().execute("UPDATE emails SET hidden=1, digested=1 WHERE id=?", (eid,))
        run.log(f"  → hidden: {result['category']} is muted")
    # "Always alert" beats "digest only" when both match.
    elif "alert" in acts or (result["priority"] >= s["alert_min_priority"] and "digest" not in acts):
        db().execute("UPDATE emails SET alert_due=1 WHERE id=?", (eid,))
    return True


def send_alerts(bundled, log):
    """Posts alerts that are due: one Slack message each, or one bundle. Unsent ones are retried next time."""
    rows = db().execute("SELECT * FROM emails WHERE alert_due=1 AND alerted=0 AND hidden=0 ORDER BY id").fetchall()
    if not rows:
        return 0
    accounts = {a["id"]: a for a in get_settings()["accounts"]}
    if bundled:
        post_blocks(f"🔔 {len(rows)} email(s) need your attention: " + "; ".join(r["subject"] or "" for r in rows)[:200],
                    bundle_blocks(rows, accounts))
        db().executemany("UPDATE emails SET alerted=1 WHERE id=?", [(r["id"],) for r in rows])
    else:
        for r in rows:
            post_blocks(alert_text(r), alert_blocks(r, accounts))
            db().execute("UPDATE emails SET alerted=1 WHERE id=?", (r["id"],))
    log(f"Slack: {len(rows)} alert(s) sent" + (" as one bundle" if bundled else ""))
    return len(rows)


def send_alert_bundle():
    run = Run("alert bundle")
    try:
        run.processed = send_alerts(True, run.log)
    except Exception as e:
        run.fail(e)
    finally:
        run.finish()


def run_once(trigger="manual"):
    """Fetch and analyse new mail. Returns the run id, or None if a run is already in progress."""
    if not _lock.acquire(blocking=False):
        return None
    run = None
    try:
        run = live["current"] = Run(trigger)
        s = get_settings()
        accounts = [a for a in s["accounts"] if a.get("enabled", True)]
        if not accounts:
            raise RuntimeError("No email account connected (Accounts page)")
        for acct in accounts:
            # One broken mailbox must not stop the others.
            try:
                msgs = fetch_new(s, acct, run.log)
                run.fetched += len(msgs)
                run.log(f"{acct['imap_user']}: {len(msgs)} new message(s) in {acct['mailbox']}")
                for m in msgs:
                    if process(s, m, run):
                        run.processed += 1
                    update_account(acct["id"], _last_uid=m["uid"])
                update_account(acct["id"], _last_check=_now(), _last_error="")
            except Exception as e:
                run.fail(e, f"{acct['imap_user']}: ")
                update_account(acct["id"], _last_check=_now(), _last_error=f"{type(e).__name__}: {e}")
        if s["alert_mode"] == "instant":
            try:
                send_alerts(False, run.log)
            except Exception as e:
                run.log(f"Slack alert failed, will retry next check: {e}")
    except Exception as e:
        if run:
            run.fail(e)
    finally:
        live["current"] = None
        if run:
            run.finish()
        _lock.release()
    return run.id if run else None


def digest_rows():
    return db().execute(
        "SELECT * FROM emails WHERE digested=0 AND alerted=0 AND alert_due=0 AND hidden=0 ORDER BY priority DESC, id"
    ).fetchall()


def digest_slots(s):
    """Digest times; the morning brief (sent by Narada, with the digest inside) takes over its own slot."""
    times = parse_times(s["digest_times"]) if s["digest_times"] else []
    brief = parse_times(s["brief_time"]) if s["brief_time"] else []
    return [t for t in times if t not in brief]


def send_digest(trigger="digest"):
    run = Run(trigger)
    try:
        rows = digest_rows()
        run.fetched = len(rows)
        if rows:
            accounts = {a["id"]: a for a in get_settings()["accounts"]}
            post_blocks(digest_text(rows), digest_blocks(rows, accounts))
            db().executemany("UPDATE emails SET digested=1 WHERE id=?", [(r["id"],) for r in rows])
            run.processed = len(rows)
            run.log(f"digest sent with {len(rows)} email(s)")
        else:
            run.log("nothing new for the digest")
    except Exception as e:
        run.fail(e)
    finally:
        # Set even on failure so a broken webhook does not retry every 20 s; the mail rolls into the next digest.
        set_setting("_last_digest", _now())
        run.finish()
    return run.id


def parse_times(text):
    """'08:00, 18:30' -> [(8, 0), (18, 30)]. Raises ValueError on bad input."""
    out = []
    for part in filter(None, (p.strip() for p in text.split(","))):
        hh, mm = part.split(":")
        h, m = int(hh), int(mm)
        if not (0 <= h < 24 and 0 <= m < 60):
            raise ValueError(part)
        out.append((h, m))
    return out


def next_digest(times, now):
    """The next digest time after `now`, today or tomorrow; None if no times are set."""
    slots = [now.replace(hour=h, minute=m, second=0, microsecond=0) for h, m in times]
    slots += [t + timedelta(days=1) for t in slots]
    return min((t for t in slots if t > now), default=None)


def due_digest(times, last_iso, now):
    """True if a digest time has passed today and no digest was sent since then."""
    last = datetime.fromisoformat(last_iso) if last_iso else None
    for h, m in times:
        slot = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if slot <= now and (last is None or last < slot):
            return True
    return False


def scheduler_tick(s, state, now):
    """One pass of the scheduler. `state` keeps the last check time between passes; `now` is epoch seconds."""
    if not s["enabled"]:
        live["next_check"] = live["next_bundle"] = None
        return
    if now - state["last_run"] >= s["interval_min"] * 60:
        state["last_run"] = now
        run_once("schedule")
    # Bundle timing is stored, so restarting the app does not push pending alerts back by a whole interval.
    last_bundle = datetime.fromisoformat(s["_last_bundle"]).timestamp() if s["_last_bundle"] else 0
    if s["alert_mode"] == "bundled" and now - last_bundle >= s["alert_batch_min"] * 60:
        if db().execute("SELECT 1 FROM emails WHERE alert_due=1 AND alerted=0 AND hidden=0").fetchone():
            send_alert_bundle()
            last_bundle = now
            set_setting("_last_bundle", datetime.fromtimestamp(now).isoformat(timespec="seconds"))
    if due_digest(digest_slots(s), s["_last_digest"], datetime.fromtimestamp(now)):
        send_digest()
    live["next_check"] = state["last_run"] + s["interval_min"] * 60
    live["next_bundle"] = max(last_bundle + s["alert_batch_min"] * 60, now) if s["alert_mode"] == "bundled" else None


def scheduler_loop():
    state = {"last_run": 0.0}
    while True:
        try:
            scheduler_tick(get_settings(), state, time.time())
        except Exception as e:
            print(f"[scheduler] {type(e).__name__}: {e}", flush=True)
        time.sleep(20)


# ---------- Ollama status for the Models page ----------

def ollama_api(s, path):
    resp = httpx.get(s["ollama_base"].rstrip("/") + path, timeout=5)
    resp.raise_for_status()
    return resp.json()


def openai_models(api_key):
    resp = httpx.get("https://api.openai.com/v1/models", headers={"Authorization": f"Bearer {api_key}"}, timeout=15)
    resp.raise_for_status()
    return sorted(m["id"] for m in resp.json()["data"] if m["id"].startswith(("gpt", "o")))


def ollama_log_tail(lines=200):
    try:
        with open(OLLAMA_LOG, errors="replace") as f:
            return "".join(deque(f, lines))
    except OSError as e:
        return f"(cannot read {OLLAMA_LOG}: {e})"
