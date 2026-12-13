"""Admin web UI. Localhost only; cross-site form posts are refused."""
import email.utils
import json
import re
import secrets
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlencode, urlparse, urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import agent, ask, assistant, gcal, money, narada, review
from .db import DEFAULTS, SECRETS, db, delete_secret, get_secret, get_settings, set_secret, set_setting

EMAIL_PROVIDERS = {
    "imap.gmail.com": "Gmail",
    "outlook.office365.com": "Outlook / Microsoft 365",
    "imap.mail.me.com": "iCloud",
    "imap.mail.yahoo.com": "Yahoo",
    "imap.mail.com": "mail.com",
}
MODEL_PROVIDERS = {"ollama": "ollama_chat/", "anthropic": "anthropic/", "openai": "openai/"}
CLAUDE_MODELS = ["claude-sonnet-5-5", "claude-haiku-5-5", "claude-opus-5-5", "claude-fable-5-2"]
TEXT_FIELDS = ("fallback_model", "local_model", "ollama_base", "digest_times", "about_me", "prompt")
INT_FIELDS = {"interval_min": (1, 1440), "max_per_run": (1, 500), "first_run_days": (0, 30),
              "alert_min_priority": (1, 6), "ollama_num_ctx": (2048, 262144), "alert_batch_min": (5, 1440)}
EMAILS_PER_PAGE, RUNS_PER_PAGE = 10, 25
# Ignoring a whole domain like gmail.com would hide most personal mail.
PUBLIC_DOMAINS = {"gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "yahoo.com",
                  "icloud.com", "me.com", "aol.com", "proton.me", "protonmail.com"}


@asynccontextmanager
async def lifespan(app):
    threading.Thread(target=agent.scheduler_loop, daemon=True).start()
    threading.Thread(target=narada.start, daemon=True).start()
    threading.Thread(target=narada.watchdog, daemon=True).start()
    threading.Thread(target=assistant.loop, args=(narada.post_dm,), daemon=True).start()
    yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
# Blocks DNS-rebinding: only requests addressed to localhost get through.
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
templates.env.filters["fromjson"] = lambda v: json.loads(v or "[]")
templates.env.filters["gb"] = lambda n: f"{(n or 0) / 1e9:.1f} GB"
templates.env.globals.update(TYPES=agent.TYPES, etype=agent.email_type)


@app.middleware("http")
async def block_cross_site_posts(request: Request, call_next):
    # Stops another website from posting forms here (e.g. swapping your Slack webhook to exfiltrate mail).
    if request.method != "GET":
        origin = request.headers.get("origin")
        if origin and urlparse(origin).netloc != request.headers.get("host"):
            return PlainTextResponse("Cross-site request blocked", status_code=403)
    return await call_next(request)


def url_with(request, **changes):
    """Current URL with some query parameters changed (None removes one). Drops the flash message."""
    params = {k: v for k, v in request.query_params.items() if k != "msg"}
    for k, v in changes.items():
        if v in (None, ""):
            params.pop(k, None)
        else:
            params[k] = str(v)
    return request.url.path + (f"?{urlencode(params)}" if params else "")


def page(request, name, **ctx):
    s = get_settings()
    base = {"s": s, "running": agent.is_running(), "msg": request.query_params.get("msg"),
            "nav": request.url.path, "accounts": {a["id"]: a for a in s["accounts"]},
            "url_with": lambda **kw: url_with(request, **kw)}
    return templates.TemplateResponse(request, name, {**base, **ctx})


def back(path, msg):
    path, _, anchor = path.partition("#")  # the message goes before the #, so the page returns to that section
    return RedirectResponse(f"{path}{'&' if '?' in path else '?'}msg={quote(msg)}" + (f"#{anchor}" if anchor else ""),
                            status_code=303)


def answer(request, path, msg, **state):
    """JSON for the page's own buttons (no reload, no jump to the top); a redirect when JavaScript is off."""
    if request.headers.get("x-fetch"):
        return JSONResponse({"msg": msg, **state})
    return back(path, msg)


def ollama_models(s):
    try:
        return [m["name"] for m in agent.ollama_api(s, "/api/tags").get("models", [])]
    except Exception:
        return []


# ---------- dashboard ----------

@app.get("/email")
def index(request: Request):
    stats = db().execute(
        """SELECT COUNT(*) AS total, COALESCE(SUM(alerted), 0) AS alerts,
                  COALESCE(SUM(error IS NOT NULL), 0) AS failed
           FROM emails WHERE created >= date('now', 'localtime')"""
    ).fetchone()
    waiting = db().execute(
        "SELECT COUNT(*) FROM emails WHERE alerted=0 AND digested=0 AND error IS NULL"
    ).fetchone()[0]
    runs = db().execute("SELECT * FROM runs ORDER BY id DESC LIMIT 5").fetchall()
    q, acct = request.query_params.get("q", "").strip(), request.query_params.get("account", "")
    where, args = [], []
    if q:
        like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        where.append("(subject LIKE ? ESCAPE '\\' OR sender LIKE ? ESCAPE '\\' OR summary LIKE ? ESCAPE '\\')")
        args += [like] * 3
    if acct:
        where.append("account = ?")
        args.append(acct)
    # shortcut: types are derived in Python, so filters cover the newest 2000 matching emails; move to SQL past that.
    recent = db().execute(f"SELECT * FROM emails {'WHERE ' + ' AND '.join(where) if where else ''} "
                          "ORDER BY id DESC LIMIT 2000", args).fetchall()
    visible = [e for e in recent if not e["hidden"]]
    counts = {k: sum(agent.email_type(e) == k for e in visible) for k in agent.TYPES}
    counts["all"], counts["ignored"] = len(visible), len(recent) - len(visible)
    view = request.query_params.get("type", "all")
    if view == "ignored":
        emails = [e for e in recent if e["hidden"]]
    elif view in agent.TYPES:
        emails = [e for e in visible if agent.email_type(e) == view]
    else:
        view, emails = "all", visible
    try:
        page_no = max(1, int(request.query_params.get("page", "1")))
    except ValueError:
        page_no = 1
    pages = max(1, -(-len(emails) // EMAILS_PER_PAGE))
    page_no = min(page_no, pages)
    start = (page_no - 1) * EMAILS_PER_PAGE
    return page(request, "index.html", runs=runs, emails=emails[start:start + EMAILS_PER_PAGE], stats=stats,
                waiting=waiting, counts=counts, view=view, q=q, acct=acct, page_no=page_no, pages=pages,
                total=len(emails), first=start + 1)


RUN_KINDS = {  # filter on the Runs page -> SQL condition on runs.trigger
    "checks": "trigger IN ('schedule', 'manual')",
    "narada": "trigger LIKE 'narada%'",
    "digests": "trigger LIKE '%digest%'",
    "alerts": "trigger = 'alert bundle'",
}


@app.get("/runs")
def runs_list(request: Request):
    kind, status = request.query_params.get("kind", ""), request.query_params.get("status", "")
    where = [RUN_KINDS[kind]] if kind in RUN_KINDS else []
    if status in ("ok", "error"):
        where.append(f"status = '{status}'")
    clause = f"WHERE {' AND '.join(where)}" if where else ""
    total = db().execute(f"SELECT COUNT(*) FROM runs {clause}").fetchone()[0]
    pages = max(1, -(-total // RUNS_PER_PAGE))
    try:
        page_no = min(max(1, int(request.query_params.get("page", "1"))), pages)
    except ValueError:
        page_no = 1
    runs = db().execute(f"SELECT * FROM runs {clause} ORDER BY id DESC LIMIT ? OFFSET ?",
                        (RUNS_PER_PAGE, (page_no - 1) * RUNS_PER_PAGE)).fetchall()
    return page(request, "runs.html", runs=runs, kind=kind, status=status, page_no=page_no, pages=pages, total=total)


@app.get("/api/live")
def api_live():
    """Polled by the dashboard every few seconds."""
    s = get_settings()
    last = db().execute("SELECT * FROM runs WHERE finished IS NOT NULL AND trigger NOT LIKE 'narada%' "
                        "AND trigger != 'assistant' ORDER BY id DESC LIMIT 1").fetchone()
    asked = db().execute("SELECT started, log FROM runs WHERE trigger LIKE 'narada%' OR trigger='assistant' "
                         "ORDER BY id DESC LIMIT 1").fetchone()
    current = agent.live["current"]
    nxt = agent.next_digest(agent.digest_slots(s), datetime.now()) if s["enabled"] else None
    return {
        "enabled": s["enabled"],
        "accounts": sum(1 for a in s["accounts"] if a.get("enabled", True)),
        "account_errors": [a["imap_user"] for a in s["accounts"] if a.get("enabled", True) and a.get("_last_error")],
        "checking": bool(current),
        "current_lines": current.lines[-3:] if current else [],
        "next_check": agent.live["next_check"],
        "last_run": {k: last[k] for k in last.keys() if k != "log"} if last else None,
        "last_finished_id": last["id"] if last else 0,
        "narada": {**narada.status, "last_question": re.sub(r"^\S+ (Question|Message): ", "", asked["log"].split("\n", 1)[0]) if asked else None,
                   "last_asked": asked["started"] if asked else None},
        "next_digest": nxt.timestamp() if nxt else None,
        "next_bundle": agent.live["next_bundle"],
        "alert_mode": s["alert_mode"],
    }


@app.post("/run")
def run_now():
    if agent.is_running():
        return back("/email", "A run is already in progress")
    threading.Thread(target=agent.run_once, args=("manual",), daemon=True).start()
    return back("/email", "Checking mail now. Refresh in a moment to see results.")


@app.post("/digest")
def digest_now():
    threading.Thread(target=agent.send_digest, args=("manual digest",), daemon=True).start()
    return back("/email", "Digest is being sent. Refresh to see the result.")


def safe_next(form):
    nxt = str(form.get("next", "/email"))
    if not nxt.startswith("/") or nxt.startswith("//"):
        return "/email"
    parts = urlsplit(nxt)
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query) if k != "msg"])
    return parts.path + (f"?{query}" if query else "")


@app.post("/emails/bulk")
async def emails_bulk(request: Request):
    form = await request.form()
    nxt, action = safe_next(form), str(form.get("action", ""))
    ids = [int(i) for i in form.getlist("ids") if str(i).isdigit()]
    if not ids:
        return back(nxt, "Select at least one email first")
    marks = ",".join("?" * len(ids))
    if action == "dismiss":
        db().execute(f"UPDATE emails SET hidden=1, digested=1, alert_due=0 WHERE id IN ({marks})", ids)
        return back(nxt, f"Dismissed {len(ids)} email(s)")
    if action == "restore":
        db().execute(f"UPDATE emails SET hidden=0 WHERE id IN ({marks})", ids)
        return back(nxt, f"Restored {len(ids)} email(s)")
    if action not in ("ignore_sender", "ignore_domain"):
        return back(nxt, "Unknown action")
    patterns, refused = set(), set()
    for (sender,) in db().execute(f"SELECT sender FROM emails WHERE id IN ({marks})", ids):
        addr = email.utils.parseaddr(sender or "")[1].lower()
        if "@" not in addr:
            continue
        domain = addr.rsplit("@", 1)[1]
        if action == "ignore_sender":
            patterns.add(addr)
        elif domain in PUBLIC_DOMAINS:
            refused.add(domain)
        else:
            patterns.add("@" + domain)
    rules = get_settings()["rules"]
    existing = {r["contains"].lower() for r in rules if r["action"] == "skip" and r["field"] == "from"}
    hidden = 0
    for pat in sorted(patterns):
        if pat not in existing:
            rules.append({"id": uuid.uuid4().hex[:8], "name": f"Ignore {pat}", "field": "from", "contains": pat,
                          "action": "skip", "enabled": True})
        hidden += db().execute(
            "UPDATE emails SET hidden=1, digested=1, alert_due=0 WHERE hidden=0 AND instr(lower(sender), ?) > 0", (pat,)
        ).rowcount
    set_setting("rules", rules)
    msg = f"Ignoring {', '.join(sorted(patterns)) or 'nothing'} from now on; hid {hidden} email(s). Undo on the Rules page."
    if refused:
        msg += f" Not ignoring whole {', '.join(sorted(refused))}: use “Ignore sender” for those."
    return back(nxt, msg)


@app.post("/types/{kind}/mute")
def types_mute(kind: str):
    if kind not in agent.TYPES:
        return PlainTextResponse("Unknown type", status_code=404)
    muted = get_settings()["muted_types"]
    label = agent.TYPES[kind][0]
    if kind in muted:
        set_setting("muted_types", [k for k in muted if k != kind])
        return back(f"/email?type={kind}", f"{label} emails will show and notify again")
    set_setting("muted_types", muted + [kind])
    rows = db().execute("SELECT * FROM emails WHERE hidden=0").fetchall()
    ids = [(e["id"],) for e in rows if agent.email_type(e) == kind]
    db().executemany("UPDATE emails SET hidden=1, digested=1, alert_due=0 WHERE id=?", ids)
    return back(f"/email?type={kind}", f"{label} muted: hid {len(ids)} email(s); new ones are hidden and never sent to Slack")


@app.get("/runs/{run_id}")
def run_detail(request: Request, run_id: int):
    run = db().execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    if not run:
        return PlainTextResponse("Run not found", status_code=404)
    emails = db().execute("SELECT * FROM emails WHERE run_id=? ORDER BY id", (run_id,)).fetchall()
    return page(request, "run.html", run=run, emails=emails)


# ---------- setup wizard ----------

def read_form(form):
    """Turns the wizard form into (settings, secrets, errors). Blank secret fields mean 'keep the saved one'."""
    def f(k):
        return str(form.get(k, "")).strip()

    errors, values = [], {k: f(k) for k in TEXT_FIELDS}
    provider = f("provider")
    choice = f(f"model_{provider}")
    values["model"] = MODEL_PROVIDERS[provider] + choice if provider in MODEL_PROVIDERS and choice else ""
    values["enabled"] = form.get("enabled") == "on"
    values["ollama_think"] = form.get("ollama_think") == "on"
    values["alert_mode"] = "bundled" if f("alert_mode") == "bundled" else "instant"
    if form.get("reset_prompt") == "on":
        values["prompt"] = DEFAULTS["prompt"]
    for key, (lo, hi) in INT_FIELDS.items():
        try:
            values[key] = int(form.get(key, ""))
            if not lo <= values[key] <= hi:
                raise ValueError
        except ValueError:
            errors.append(f"{key.replace('_', ' ')} must be a whole number from {lo} to {hi}")
    try:
        agent.parse_times(values["digest_times"])
    except ValueError:
        errors.append("Digest times must look like 08:00,18:00")
    if not values["model"]:
        errors.append("Choose an AI model")
    for key in ("fallback_model", "local_model"):
        if values[key] and "/" not in values[key]:
            errors.append(f"{key.replace('_', ' ')} needs a provider prefix, e.g. ollama_chat/qwen3.5:27b")
    if not values["ollama_base"].startswith(("http://", "https://")):
        errors.append("Ollama URL must start with http:// or https://")
    secrets = {k: f(k) for k in SECRETS if f(k)}
    if "slack_webhook" in secrets and not secrets["slack_webhook"].startswith(agent.SLACK_PREFIX):
        errors.append(f"Slack webhook must start with {agent.SLACK_PREFIX}")
    return values, secrets, errors


def setup_page(request, **ctx):
    s = ctx.pop("s", None) or get_settings()
    provider = next((p for p, pre in MODEL_PROVIDERS.items() if s["model"].startswith(pre)), "ollama")
    current = s["model"].split("/", 1)[-1]
    return page(request, "setup.html", s=s, secret_set={k: bool(get_secret(k)) for k in SECRETS},
                email_providers=EMAIL_PROVIDERS, provider=provider, current_model=current,
                local_models=ollama_models(s), claude_models=CLAUDE_MODELS, **ctx)


@app.get("/settings")
def settings_redirect():
    return RedirectResponse("/setup", status_code=301)


@app.get("/setup")
def setup(request: Request):
    return setup_page(request)


@app.post("/setup")
async def setup_save(request: Request):
    values, secrets, errors = read_form(await request.form())
    if errors:
        return setup_page(request, errors=errors, s={**get_settings(), **values})
    for k, v in values.items():
        set_setting(k, v)
    for k, v in secrets.items():
        set_secret(k, v)
    return back("/", "Setup saved" + (" — the agent is on." if values["enabled"] else ". The schedule is off."))


def ok(message, **extra):
    return JSONResponse({"ok": True, "message": message, **extra})


def fail(e):
    return JSONResponse({"ok": False, "message": f"{type(e).__name__}: {e}" if isinstance(e, Exception) else e})


@app.post("/api/test-slack")
async def api_test_slack(request: Request):
    _, secrets, _ = read_form(await request.form())
    try:
        await run_in_threadpool(agent.slack_post, ":wave: Test message from Sahayak.", secrets.get("slack_webhook"))
        return ok("Sent. Check your Slack channel.")
    except Exception as e:
        return fail(e)


@app.post("/api/slack-preview")
async def api_slack_preview(request: Request):
    _, secrets, _ = read_form(await request.form())
    try:
        alerts, digest = await run_in_threadpool(agent.send_preview, secrets.get("slack_webhook"))
        if not alerts and not digest:
            return fail("Nothing to preview yet: check some mail first")
        return ok(f"Sent a sample alert and a digest of {digest} waiting email(s). Check Slack.")
    except Exception as e:
        return fail(e)


@app.post("/api/test-model")
async def api_test_model(request: Request):
    values, secrets, _ = read_form(await request.form())
    if not values["model"]:
        return fail("Choose a model first")
    key = secrets.get("anthropic_api_key") if values["model"].startswith("anthropic/") else secrets.get("openai_api_key")
    t0 = time.monotonic()
    try:
        text, _ = await run_in_threadpool(
            agent.complete, {**get_settings(), **values}, values["model"],
            [{"role": "user", "content": "Reply with one short friendly sentence confirming you work."}], key)
        return ok(f"{values['model']} answered in {time.monotonic() - t0:.1f} s: {text.strip()[:200]}")
    except Exception as e:
        return fail(e)


@app.post("/api/openai-models")
async def api_openai_models(request: Request):
    _, secrets, _ = read_form(await request.form())
    key = secrets.get("openai_api_key") or get_secret("openai_api_key")
    if not key:
        return fail("Enter your OpenAI API key first")
    try:
        models = await run_in_threadpool(agent.openai_models, key)
        return ok(f"Loaded {len(models)} models. Pick one in the Model box.", models=models)
    except Exception as e:
        return fail(e)


# ---------- mail accounts ----------

def account_form(form):
    """(account fields, password or "", errors) from the add-account wizard."""
    def f(k):
        return str(form.get(k, "")).strip()

    host = (f("imap_host_custom") if f("imap_preset") == "other" else f("imap_preset")).lower()
    acct = {"imap_host": host, "imap_user": f("imap_user"), "mailbox": f("mailbox") or "INBOX"}
    errors = []
    if not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", host):
        errors.append("Choose a provider, or enter a server name like imap.example.com")
    if "@" not in acct["imap_user"]:
        errors.append("Enter the full email address")
    return acct, f("imap_password"), errors


def find_account(accounts, acct):
    return next((a for a in accounts if a["imap_user"].lower() == acct["imap_user"].lower()
                 and a["imap_host"] == acct["imap_host"]), None)


def mailbox_count(acct, password=None):
    with agent.open_mailbox(acct, password) as (_, count):
        return count


def accounts_page(request, **ctx):
    return page(request, "accounts.html", email_providers=EMAIL_PROVIDERS, **ctx)


@app.get("/accounts")
def accounts(request: Request):
    return accounts_page(request)


@app.post("/accounts")
async def accounts_add(request: Request):
    acct, password, errors = account_form(await request.form())
    accounts = get_settings()["accounts"]
    existing = find_account(accounts, acct)
    if not password and not existing:
        errors.append("Enter the app password")
    if errors:
        return accounts_page(request, errors=errors, draft=acct)
    try:  # only save accounts that actually work
        await run_in_threadpool(mailbox_count, {**(existing or {}), **acct}, password or None)
    except Exception as e:
        return accounts_page(request, errors=[f"Could not connect to {acct['imap_user']}: {type(e).__name__}: {e}"], draft=acct)
    if existing:
        if existing["mailbox"] != acct["mailbox"]:
            existing.update(_last_uid=0, _uidvalidity=0)  # a different folder has its own message numbers
        existing.update(acct, _last_error="")
        acct_id = existing["id"]
    else:
        acct_id = "a" + uuid.uuid4().hex[:7]
        accounts.append({"id": acct_id, **acct, "enabled": True, "_last_uid": 0, "_uidvalidity": 0})
    if password:
        set_secret(f"imap_password:{acct_id}", password)
    set_setting("accounts", accounts)
    return back("/accounts", f"{'Updated' if existing else 'Connected'} {acct['imap_user']}. It is checked on the next run.")


@app.post("/api/test-account")
async def api_test_account(request: Request):
    acct, password, errors = account_form(await request.form())
    if errors:
        return fail(" ".join(errors))
    existing = find_account(get_settings()["accounts"], acct)
    try:
        count = await run_in_threadpool(mailbox_count, {**(existing or {}), **acct}, password or None)
        return ok(f"Connected. {count} messages in {acct['mailbox']}.")
    except Exception as e:
        return fail(e)


def _account_action(acct_id, change):
    accounts = get_settings()["accounts"]
    acct = next((a for a in accounts if a["id"] == acct_id), None)
    if acct is None:
        return None, accounts
    change(accounts, acct)
    set_setting("accounts", accounts)
    return acct, accounts


@app.post("/accounts/{acct_id}/toggle")
def accounts_toggle(acct_id: str):
    acct, _ = _account_action(acct_id, lambda _, a: a.update(enabled=not a.get("enabled", True)))
    if not acct:
        return back("/accounts", "Account not found")
    return back("/accounts", f"{acct['imap_user']} {'resumed' if acct['enabled'] else 'paused'}")


@app.post("/accounts/{acct_id}/delete")
def accounts_delete(acct_id: str):
    acct, _ = _account_action(acct_id, lambda accounts, a: accounts.remove(a))
    if not acct:
        return back("/accounts", "Account not found")
    delete_secret(f"imap_password:{acct_id}")
    return back("/accounts", f"Removed {acct['imap_user']}. Emails already processed stay on the dashboard.")


@app.post("/accounts/{acct_id}/test")
def accounts_test(acct_id: str):
    acct = next((a for a in get_settings()["accounts"] if a["id"] == acct_id), None)
    if not acct:
        return back("/accounts", "Account not found")
    try:
        return back("/accounts", f"{acct['imap_user']}: connected, {mailbox_count(acct)} messages in {acct['mailbox']}")
    except Exception as e:
        return back("/accounts", f"{acct['imap_user']}: {type(e).__name__}: {e}")


# ---------- Narada (Slack chat bot) ----------

def narada_page(request, **ctx):
    return page(request, "narada.html", narada=narada.status, manifest=narada.MANIFEST,
                secret_set={k: bool(get_secret(k)) for k in SECRETS}, **ctx)


@app.get("/narada")
def narada_view(request: Request):
    return narada_page(request)


@app.post("/narada")
async def narada_save(request: Request):
    form = await request.form()
    bot, app_tok = str(form.get("slack_bot_token", "")).strip(), str(form.get("slack_app_token", "")).strip()
    users = " ".join(str(form.get("narada_users", "")).replace(",", " ").split()).upper()
    errors = []
    if bot and not bot.startswith("xoxb-"):
        errors.append("The bot token starts with xoxb- (OAuth & Permissions page)")
    if app_tok and not app_tok.startswith("xapp-"):
        errors.append("The app token starts with xapp- (Basic Information → App-Level Tokens)")
    if not re.fullmatch(r"([UW][A-Z0-9]{6,}\s?)*", users):
        errors.append("Member IDs look like U012AB3CD4, separated by spaces or commas")
    if not users:
        errors.append("Add at least your own Slack member ID, otherwise Narada answers nobody")
    if errors:
        return narada_page(request, errors=errors)
    if bot:
        set_secret("slack_bot_token", bot)
    if app_tok:
        set_secret("slack_app_token", app_tok)
    set_setting("narada_users", users)
    await run_in_threadpool(narada.start)
    return back("/narada", narada.status["detail"])


@app.post("/api/narada-ask")
async def api_narada_ask(request: Request):
    question = str((await request.form()).get("question", "")).strip()
    if not question:
        return fail("Type a question first")
    reply = await run_in_threadpool(narada.answer, question, "narada (web test)")
    return ok(reply)


# ---------- rules ----------

def rules_page(request, **ctx):
    return page(request, "rules.html", rules=get_settings()["rules"], fields=agent.RULE_FIELDS,
                actions=agent.RULE_ACTIONS, **ctx)


@app.get("/rules")
def rules(request: Request):
    return rules_page(request)


@app.post("/rules")
async def rules_create(request: Request):
    form = await request.form()
    rule = {k: str(form.get(k, "")).strip() for k in ("name", "field", "contains", "action")}
    errors = []
    if rule["field"] not in agent.RULE_FIELDS:
        errors.append("Choose where to look")
    if not any(w.strip() for w in rule["contains"].split(",")):
        errors.append("Enter at least one word or address to look for")
    if rule["action"] not in agent.RULE_ACTIONS:
        errors.append("Choose what should happen")
    if errors:
        return rules_page(request, errors=errors, draft=rule)
    rule["name"] = rule["name"] or f"{agent.RULE_FIELDS[rule['field']]} contains {rule['contains']}"[:60]
    rule.update(id=uuid.uuid4().hex[:8], enabled=True)
    set_setting("rules", get_settings()["rules"] + [rule])
    return back("/rules", f"Rule “{rule['name']}” created")


@app.post("/rules/{rule_id}/toggle")
def rules_toggle(rule_id: str):
    rules = get_settings()["rules"]
    for r in rules:
        if r["id"] == rule_id:
            r["enabled"] = not r.get("enabled", True)
    set_setting("rules", rules)
    return back("/rules", "Rule updated")


@app.post("/rules/{rule_id}/delete")
def rules_delete(rule_id: str):
    set_setting("rules", [r for r in get_settings()["rules"] if r["id"] != rule_id])
    return back("/rules", "Rule deleted")


# ---------- personal assistant ----------

ITEM_ACTIONS = {"done": "pa_done", "track": "pa_track", "track_always": "pa_track_always", "dismiss": "pa_dismiss",
                "never": "pa_never", "delete": "pa_undo"}


@app.get("/assistant")
def assistant_get(request: Request):
    return assistant_view(request)


def assistant_view(request, **ctx):
    now, s = datetime.now(), get_settings()
    rows = lambda sql, *a: db().execute(sql, a).fetchall()
    active = rows("SELECT * FROM items WHERE status='active' ORDER BY due")
    view = request.query_params.get("kind", "all")
    soon = (now + timedelta(days=30)).isoformat(timespec="minutes")
    days, cal_error = [], ""
    if gcal.connected():
        today = gcal.day_start(now)
        evs, cal_error = gcal.between(today, today + timedelta(days=7))
        for e in evs:
            d = max(e["start"].date(), today.date())
            if not days or days[-1][0] != d:
                days.append((d, []))
            days[-1][1].append(e)
    return page(request, "assistant.html", view=view, now=now, cal_days=days, cal_error=cal_error,
                cal_connected=gcal.connected(), cal_link=gcal.has_link(), gcal_write=gcal.can_write(), google_redirect=google_redirect(request),
                google_client=bool(get_secret(gcal.CLIENT_ID)), narada_ok=narada.status["state"] == "connected",
                items=[i for i in active if view in ("all", i["kind"])],
                counts={"all": len(active), **{k: sum(i["kind"] == k for i in active) for k in assistant.KINDS}},
                suggested=rows("SELECT * FROM items WHERE status='suggested' ORDER BY due"),
                done=rows("SELECT * FROM items WHERE status='done' ORDER BY id DESC LIMIT 8"),
                facts=rows("SELECT * FROM memory ORDER BY id DESC"),
                replies=[{**dict(r), **json.loads(r["payload"])} for r in
                         rows("SELECT * FROM actions WHERE kind='email_reply' ORDER BY id DESC LIMIT 15")],
                gcal_link=assistant.gcal_link,
                next_fire={r["item_id"]: datetime.fromisoformat(r["at"]) for r in rows(
                    "SELECT item_id, min(fire_at) AS at FROM reminders WHERE sent_at IS NULL GROUP BY item_id")},
                overdue=sum(i["due"] < now.isoformat(timespec="minutes") for i in active),
                bills_30=assistant.totals([i for i in active if i["kind"] == "bill" and i["due"] <= soon]),
                KINDS=assistant.KINDS, RECUR=assistant.RECUR, fmt_when=assistant.fmt_when,
                relative=assistant.relative, due_of=assistant.due_of, **ctx)


@app.post("/assistant/items")
async def assistant_add(request: Request):
    form = await request.form()
    f = {k: str(form.get(k, "")).strip() for k in ("kind", "title", "date", "time", "amount", "recur", "lead_days")}
    s, errors = get_settings(), []
    if f["kind"] not in assistant.KINDS:
        errors.append("Choose what it is")
    if not f["title"]:
        errors.append("Give it a name")
    due = assistant.parse_due(f"{f['date']} {f['time']}".strip(), f["kind"], s["remind_hour"])
    if not due:
        errors.append("Pick a due date")
    if f["recur"] not in ("", *assistant.RECUR):
        errors.append("Choose how often it repeats")
    try:
        lead = sorted({int(x) for x in re.split(r"[\s,]+", f["lead_days"]) if x}, reverse=True)
        if any(not 0 <= d <= 365 for d in lead):
            raise ValueError
    except ValueError:
        lead = []
        errors.append("Days before must be numbers between 0 and 365, e.g. 14, 7, 3")
    if errors:
        return assistant_view(request, errors=errors, draft=f)
    item_id, times = assistant.add_item(s, f["kind"], f["title"][:120], due, f["amount"][:40], f["recur"],
                                        lead or None, source="web")
    cal = await run_in_threadpool(assistant.sync_cal, item_id)
    return back("/assistant", f"Added “{f['title']}”. " + assistant.reminders_text(times) +
                (" " + assistant.notification_text(cal) if cal else ""))


@app.post("/assistant/items/{item_id}/{action}")
def assistant_item_action(item_id: int, action: str):
    if action not in ITEM_ACTIONS:
        return back("/assistant", "Unknown action")
    return back("/assistant", assistant.notification_text(assistant.on_action(ITEM_ACTIONS[action], str(item_id))))


@app.post("/assistant/calendar")
async def assistant_calendar(request: Request):
    form = await request.form()
    url, brief = str(form.get("ics_url", "")).strip(), str(form.get("brief_time", "")).strip()
    errors = []
    try:
        if brief and len(agent.parse_times(brief)) != 1:
            raise ValueError
    except ValueError:
        errors.append("Brief time must be one time like 08:00, or empty to turn the brief off")
    if url:
        errors += [e for e in [gcal.check_url(url)] if e]
        if not errors:
            try:  # only save a calendar that can actually be read
                cal = await run_in_threadpool(gcal.load, url, True)
                now = gcal.day_start(datetime.now())
                count = len(gcal.events(cal, now, now + timedelta(days=7)))
            except Exception as e:
                errors.append(f"Could not read that calendar: {type(e).__name__}: {e}")
    if errors:
        return assistant_view(request, errors=errors)
    set_setting("brief_time", brief)
    msg = f"Morning brief at {brief}." if brief else "Morning brief turned off."
    if url:
        set_secret(gcal.SECRET, url)
        msg = f"Calendar connected: {count} event(s) in the next 7 days. " + msg
    return back("/assistant", msg)


@app.post("/assistant/calendar/remove")
def assistant_calendar_remove():
    delete_secret(gcal.SECRET)
    gcal._cache.update(url=None, cal=None)
    return back("/assistant", "Calendar disconnected")


_oauth_states = set()


def google_redirect(request):
    # Always "localhost": the exact address registered in Google Cloud, whichever host the page was opened on.
    return str(request.url_for("assistant_google_callback").replace(hostname="localhost"))


@app.post("/assistant/google")
async def assistant_google(request: Request):
    form = await request.form()
    client_id, client_secret = (str(form.get(k, "")).strip() for k in ("client_id", "client_secret"))
    if client_id and not client_id.endswith(".apps.googleusercontent.com"):
        return assistant_view(request, errors=["That isn't a Google client ID: it ends in .apps.googleusercontent.com"])
    if client_id:
        set_secret(gcal.CLIENT_ID, client_id)
    if client_secret:
        set_secret(gcal.CLIENT_SECRET, client_secret)
    if not (get_secret(gcal.CLIENT_ID) and get_secret(gcal.CLIENT_SECRET)):
        return assistant_view(request, errors=["Paste both the client ID and the client secret"])
    state = secrets.token_urlsafe(24)
    _oauth_states.add(state)
    return RedirectResponse(gcal.auth_url(google_redirect(request), state), status_code=303)


@app.get("/assistant/google/callback")
async def assistant_google_callback(request: Request):
    q = request.query_params
    if q.get("state") not in _oauth_states:  # not a sign-in this app started
        return back("/assistant", "Google sign-in expired or wasn't started here. Try Connect again.")
    _oauth_states.discard(q["state"])
    if q.get("error") or not q.get("code"):
        return back("/assistant", f"Google sign-in cancelled ({q.get('error', 'no code')}).")
    try:
        await run_in_threadpool(gcal.finish_auth, q["code"], google_redirect(request))
    except Exception as e:
        return back("/assistant", f"Google sign-in failed: {e}")
    return back("/assistant", "Google Calendar connected: Narada will now add appointments to it.")


@app.post("/assistant/google/remove")
def assistant_google_remove():
    gcal.disconnect()
    return back("/assistant", "Narada can no longer add events to Google Calendar.")


# ---------- money ----------

@app.get("/money")
def money_get(request: Request):
    return money_view(request)


def money_view(request, **ctx):
    now = datetime.now()
    o = money.overview(now)
    cats, monthly = money.spending(now)
    txns = money.transactions(now)
    regs = money.regular(now, include_ignored=True)
    stmts = db().execute("SELECT * FROM statements ORDER BY account, end DESC").fetchall()
    accounts = {}
    for r in stmts:
        if r["ok"]:
            a = accounts.setdefault(r["account"], {"count": 0, "first": r["start"], "last": r["end"]})
            a["count"] += 1
            a["first"] = min(a["first"], r["start"])
    prefs = money.prefs()
    months = list(monthly.values())
    return page(request, "money.html", now=now, o=o, cats=cats, monthly=monthly, folder=money.folder(),
                txns=txns, top=money.top_payees(txns), renewals=money.renewals(now, o), cash=money.cash(now),
                insights=money.insights(now, o, cats, monthly, txns),
                avg_in=sum(m["in"] for m in months) / max(len(months), 1),
                avg_out=sum(m["out"] for m in months) / max(len(months), 1),
                max_month=max([max(m["in"], m["out"]) for m in months] or [1]),
                stopped=[r for r in regs if not r["active"] and not r["ignored"]],
                ignored=[r for r in regs if r["ignored"]], accounts=accounts,
                problems=[r for r in stmts if not r["ok"]], categories=money.category_names(),
                private=money.private_payees(),
                card_off={k[5:] for k, v in prefs.items() if k.startswith("card:") and v["ignored"]},
                first_reminder=money.first_reminder,
                spend_12=sum(c["total"] for c in cats), fmt=money.money_text,
                ai=get_settings().get("money_review"), ai_running=review.state["running"],
                ai_models=ask.models(get_settings()), statement_count=sum(a["count"] for a in accounts.values()), **ctx)


@app.post("/money/scan")
async def money_scan(request: Request):
    form = await request.form()
    where = str(form.get("folder", "")).strip()
    if where and where != str(money.folder()):
        if not Path(where).expanduser().is_dir():
            return money_view(request, errors=[f"There's no folder at {where}"])
        set_setting("statements_dir", where)
    new = await run_in_threadpool(money.scan, narada.post_dm if narada.status["state"] == "connected" else None)
    bad = sum(not n["ok"] for n in new)
    return back("/money", f"Read {len(new) - bad} new statement(s)" + (f", {bad} couldn't be used" if bad else "") +
                ("." if new else ": nothing new in the folder."))


@app.post("/money/regular")
async def money_regular(request: Request):
    form = await request.form()
    key, action = money.resolve(str(form.get("key", ""))), str(form.get("action", ""))
    payee = money.resolve(str(form.get("payee", "")))
    if action in ("remind", "unremind"):
        msg = await run_in_threadpool(money.remind, key, action == "remind")
        on = msg.startswith("🔔")
        item_id = (money.prefs().get(money.resolve(key)) or {"item_id": None})["item_id"] if on else None
        first = money.first_reminder(item_id) if item_id else None
        if on and narada.status["state"] == "connected":  # a confirmation where the reminders will arrive
            await run_in_threadpool(narada.post_dm, assistant.plain(msg + " (set on the Money page)"))
        return answer(request, "/money#regular", msg, on=on,
                      when=f"Reminder {first:%a %d %b}" if first else "Reminder on the day" if on else "")
    elif action in ("ignore", "unignore"):
        if action == "ignore":
            await run_in_threadpool(money.remind, key, False)
        money.set_pref(key, ignored=int(action == "ignore"))
        msg = "Marked as not a regular payment." if action == "ignore" else "Back in your regular payments."
        return answer(request, "/money#regular", msg, hidden=action == "ignore")
    elif action == "category" and str(form.get("category", "")) in money.category_names():
        money.set_pref(f"payee:{payee}", category=str(form["category"]))
        msg = f"{money.nice(payee)} is now in {form['category']}."
        return answer(request, "/money#regular", msg, category=str(form["category"]))
    elif action in ("private", "public") and payee:
        name = payee
        money.set_pref(f"payee:{name}", private=int(action == "private"))
        await run_in_threadpool(money.sync_items, get_settings(), datetime.now())  # reminder titles follow
        msg = f"Now shown as {money.masked(name)}." if action == "private" else f"{money.nice(name)} is shown by name again."
        return answer(request, "/money#statements", msg, reload=True)
    return answer(request, "/money#regular", "Unknown action", error=True)


@app.post("/money/card")
async def money_card(request: Request):
    form = await request.form()
    account, on = str(form.get("account", "")), form.get("on") == "1"
    money.set_pref(f"card:{account}", ignored=int(not on))
    if on:
        await run_in_threadpool(money.sync_items, get_settings(), datetime.now())
    else:
        for row in db().execute("SELECT id FROM items WHERE source='statement' AND status='active' AND "
                                "(provider=? OR provider LIKE ? OR provider=?)",
                                (f"card:{account}", f"promo:{account}:%", f"fee:{account}")).fetchall():
            db().execute("DELETE FROM reminders WHERE item_id=?", (row["id"],))
            db().execute("DELETE FROM items WHERE id=?", (row["id"],))
    return answer(request, "/money#cards", f"Reminders {'on' if on else 'off'} for {account}.", on=on)


@app.post("/assistant/brief")
def assistant_brief_now():
    if narada.status["state"] != "connected":
        return back("/assistant", "Narada isn't connected to Slack, so the brief can't be sent (Narada page).")
    threading.Thread(target=assistant.send_brief, args=(narada.post_dm,), kwargs={"trigger": "manual brief"},
                     daemon=True).start()
    return back("/assistant", "Sending the brief to your Narada DM in Slack.")


@app.post("/assistant/memory")
async def assistant_remember(request: Request):
    fact = assistant.redact(str((await request.form()).get("text", "")).strip())[:500]
    if fact:
        db().execute("INSERT INTO memory(text, created) VALUES(?, ?)", (fact, agent._now()))
    return back("/assistant", "Noted" if fact else "Type something to remember")


@app.post("/assistant/memory/{fact_id}/delete")
def assistant_forget(fact_id: int):
    assistant.on_action("pa_forget", str(fact_id))
    return back("/assistant", "Forgotten")


@app.post("/assistant/providers/{which}/remove")
async def assistant_provider_remove(request: Request, which: str):
    if which in ("track_always", "track_never"):
        assistant.set_provider_list(which, str((await request.form()).get("name", "")), False)
    return back("/assistant", "Removed")


# ---------- models ----------

def models_page(request, **ctx):
    s = get_settings()
    status = {}
    for key, path in (("installed", "/api/tags"), ("loaded", "/api/ps")):
        try:
            status[key] = agent.ollama_api(s, path).get("models", [])
        except Exception as e:
            status[key], status["error"] = [], f"Cannot reach Ollama at {s['ollama_base']}: {e}"
    return page(request, "models.html", log=agent.ollama_log_tail(), claude_models=CLAUDE_MODELS, **status, **ctx)


@app.get("/models")
def models(request: Request):
    return models_page(request)


@app.post("/models/test")
async def models_test(request: Request):
    form = await request.form()
    model, prompt = str(form.get("model", "")).strip(), str(form.get("prompt", "")).strip()
    test = {"model": model, "prompt": prompt}
    if not model or not prompt:
        test["error"] = "Enter a model and a prompt"
        return models_page(request, test=test)
    t0 = time.monotonic()
    try:
        test["output"], test["tokens"] = await run_in_threadpool(
            agent.complete, get_settings(), model, [{"role": "user", "content": prompt}])
    except Exception as e:
        test["error"] = f"{type(e).__name__}: {e}"
    test["latency_ms"] = int((time.monotonic() - t0) * 1000)
    return models_page(request, test=test)


# ---------- Ask Narada ----------

@app.get("/ask")
def ask_page(request: Request):
    s = get_settings()
    return page(request, "ask.html", models=ask.models(s), default=s["local_model"])


@app.post("/ask")
async def ask_post(request: Request):
    body = await request.json()
    question = str(body.get("question") or "").strip()
    if not question:
        return JSONResponse({"answer": "Ask me something first.", "actions": []})
    history = body.get("history") if isinstance(body.get("history"), list) else []
    return JSONResponse(await run_in_threadpool(ask.ask, question, str(body.get("model") or ""), history))


@app.post("/ask/action")
async def ask_action(request: Request):
    return JSONResponse({"msg": await run_in_threadpool(ask.act, await request.json())})


@app.post("/money/review")
async def money_review(request: Request):
    body = await request.json()
    return JSONResponse(await run_in_threadpool(review.run, str(body.get("model") or "")))


# ---------- Home: everything at a glance ----------

ITEM_ICON = {"bill": "💷", "renewal": "🔁", "appointment": "📅", "reminder": "🔔"}


def home_data(now):
    s = get_settings()
    stamp, week = now.isoformat(timespec="minutes"), (now + timedelta(days=7)).isoformat(timespec="minutes")
    today = db().execute("SELECT COUNT(*) AS total, COALESCE(SUM(alerted), 0) AS alerts FROM emails "
                         "WHERE created >= date('now', 'localtime')").fetchone()
    recent = db().execute("SELECT * FROM emails WHERE created>=? AND hidden=0 AND error IS NULL ORDER BY id DESC "
                          "LIMIT 300", ((now - timedelta(days=3)).isoformat(timespec="seconds"),)).fetchall()
    attention = [e for e in recent if agent.email_type(e) in ("urgent", "action")]
    last_check = db().execute("SELECT * FROM runs WHERE trigger IN ('schedule', 'manual') ORDER BY id DESC LIMIT 1").fetchone()
    items = db().execute("SELECT * FROM items WHERE status='active' ORDER BY due").fetchall()
    overdue = [i for i in items if i["due"] < stamp]
    this_week = [i for i in items if stamp <= i["due"] <= week]
    suggested = db().execute("SELECT COUNT(*) FROM items WHERE status='suggested'").fetchone()[0]
    replies = db().execute("SELECT COUNT(*) FROM actions WHERE status='proposed'").fetchone()[0]

    o, stale, cash = None, [], None
    latest = db().execute("SELECT account, max(end) AS end FROM statements WHERE ok=1 GROUP BY account").fetchall()
    if latest:
        o, cash = money.overview(now), money.cash(now)
        replaced = {c["account"] for c in money.cards(now) if c["stale"]}  # old card numbers get no new statements
        stale = [r for r in latest if r["account"] not in replaced and (now.date() - date.fromisoformat(r["end"])).days > 35]
    ai = s.get("money_review")
    statements = db().execute("SELECT COUNT(*) FROM statements WHERE ok=1").fetchone()[0]
    evs, cal_err = gcal.between(gcal.day_start(now), gcal.day_start(now) + timedelta(days=3)) if gcal.connected() else ([], "")

    key = []  # most urgent first: (tone, icon, title, detail, link)
    add = lambda *x: key.append(dict(zip(("tone", "icon", "title", "detail", "link"), x)))
    if overdue:
        add("bad", "⏰", f"{len(overdue)} reminder{'s' * (len(overdue) > 1)} overdue",
            ", ".join(i["title"] for i in overdue[:4]), "/assistant")
    for c in (o["cards"] if o else []):
        if c["due"] and 0 <= (c["due"] - now.date()).days <= 3:
            add("warn", "💳", f"{c['account']} payment {money.fmt(c['due'], now)}", money.pay_text(c), "/money#cards")
        elif c["due"] and c["due"] < now.date() and c["debit"] is None and c["balance"]:
            add("bad", "💳", f"{c['account']}: was due {c['due']:%a %d %b}",
                f"{money.money_text(c['balance'])}, no Direct Debit: check it was paid", "/money#cards")
    urgent = [e for e in attention if agent.email_type(e) == "urgent"]
    if urgent:
        add("bad", "🔴", f"{len(urgent)} urgent email{'s' * (len(urgent) > 1)} in 3 days",
            "; ".join(f"{e['sender'].split('<')[0].strip()}: {e['subject']}" for e in urgent[:2]), "/email?type=urgent")
    if replies:
        add("warn", "✉️", f"{replies} email repl{'ies' if replies > 1 else 'y'} waiting for your OK",
            "Narada drafted them: approve or cancel in Slack", "/assistant")
    if suggested:
        add("info", "📥", f"{suggested} bill{'s' * (suggested > 1)} or appointment{'s' * (suggested > 1)} found in email",
            "Confirm them to get reminders", "/assistant")
    for i in [i for i in (ai or {}).get("insights", []) if i["severity"] == "high"][:2]:
        add("bad", "🧠", i["title"], i["detail"], "/money#review")
    if stale:
        add("info", "📄", "Time for new statements", ", ".join(money.short(r["account"]) for r in stale) +
            f": the latest ends {min(r['end'] for r in stale)}. Put the new PDFs in the statements folder.", "/money#statements")
    if ai and ai.get("statements") != statements:
        add("info", "🔄", "New statements since the last AI review", "Run it again to include them", "/money#review")
    if not s["enabled"] or not s["accounts"]:
        add("warn", "⏸️", "Mail checking is off", "Turn it on in Setup", "/setup")
    if narada.status["state"] != "connected":
        add("warn", "💬", "Narada isn't connected to Slack", narada.status["detail"], "/narada")
    if cal_err:
        add("warn", "📅", "Couldn't read your calendar", cal_err[:160], "/assistant")

    setup = [  # (label, ok, detail, link)
        ("Mailboxes", bool(s["accounts"]), f"{len(s['accounts'])} connected" if s["accounts"] else "none yet", "/accounts"),
        ("Mail checks", bool(s["enabled"]), f"every {s['interval_min']} min" if s["enabled"] else "paused", "/setup"),
        ("Narada (Slack)", narada.status["state"] == "connected", narada.status["detail"], "/narada"),
        ("Google Calendar", gcal.connected(), ("read + write" if gcal.can_write() else "read only") if gcal.connected()
         else "not connected", "/assistant"),
        ("Statements", bool(statements), f"{statements} read" if statements else "none yet", "/money#statements"),
        ("AI model", True, s["local_model"].split("/", 1)[-1], "/models"),
    ]
    return dict(today=today, attention=attention[:6], attention_count=len(attention), last_check=last_check,
                items=items, overdue=overdue, this_week=this_week, o=o, cash=cash, ai=ai, evs=evs, key=key,
                setup=setup, waiting=db().execute("SELECT COUNT(*) FROM emails WHERE alerted=0 AND digested=0 "
                                                  "AND error IS NULL").fetchone()[0])


@app.get("/")
def home(request: Request):
    now = datetime.now()
    return page(request, "home.html", now=now, fmt=money.money_text, due_of=assistant.due_of,
                relative=assistant.relative, icon=ITEM_ICON, **home_data(now))
