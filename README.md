# Sahayak

*Sahayak* (सहायक, "helper") is a private personal assistant that runs on your own Mac. It reads your email,
keeps track of your bills, renewals and appointments, reads your bank and credit card statements, and tells you
what needs your attention. You use it through a web app on your Mac and through **Narada**, its assistant,
in Slack.

- **Email**: reads new mail from any IMAP mailbox (Gmail, Outlook, iCloud, Yahoo…), summarises and sorts each email,
  sends an instant Slack alert for important ones (with suggested actions and reply drafts) and a digest of the rest.
  It never marks mail as read, moves or deletes it.
- **Reminders**: bills, renewals, appointments and to-dos, reminded 14, 7 and 3 days before and on the day.
  It spots bills and appointments in your email and asks before tracking them.
- **Money**: reads your statement PDFs to find subscriptions and other regular payments, price rises, card payments
  due, 0% offers, interest and fees, and where your money goes. An AI review points out anything unusual.
- **Calendar**: reads your Google Calendar for the morning brief and "what's on tomorrow?", and can add
  appointments to it.
- **Ask Narada**: a chat, in the app or in Slack, about anything above. Each answer can come with buttons such as
  "Remind me".
- **Replies**: Narada drafts email replies for you; nothing is sent until you tap Send.

**Private by default.** Everything runs on your Mac with a local AI model ([Ollama](https://ollama.com)).
Passwords and keys stay in the macOS Keychain, and the web app is only reachable from your own Mac.
You can choose a cloud model (Claude or GPT) instead. Every page that sends data to one says so.

---

## Contents

1. [What you need](#1-what-you-need)
2. [Install](#2-install)
3. [Set up the local AI model (Ollama)](#3-set-up-the-local-ai-model-ollama)
4. [Start Sahayak](#4-start-sahayak)
5. [First-time setup](#5-first-time-setup)
6. [Using Sahayak](#6-using-sahayak)
7. [AI models in detail](#7-ai-models-in-detail)
8. [Run it in the background](#8-run-it-in-the-background)
9. [Where your data is stored](#9-where-your-data-is-stored)
10. [Settings reference](#10-settings-reference)
11. [Troubleshooting](#11-troubleshooting)
12. [For developers](#12-for-developers)

---

## 1. What you need

| | |
|---|---|
| **A Mac** | macOS on Apple silicon (M1 or newer) is recommended for local models. The login service and Keychain storage are macOS-specific. |
| **Memory** | 16 GB RAM is the minimum for a useful local model; 32 GB or more for the recommended one (see [§3](#3-set-up-the-local-ai-model-ollama)). |
| **Disk** | About 1 GB for Sahayak, plus 6–25 GB per local model. |
| **An email account** | Any IMAP mailbox. You'll create an *app password* for it (not your normal password). |
| **Slack** (recommended) | A Slack workspace for alerts, digests, reminders and chatting with Narada. A free workspace just for yourself works well. Without Slack, the web app still works. |
| **Google Calendar** (optional) | For the calendar features. |
| **Statement PDFs** (optional) | For the Money features. Supported now: HSBC UK current account, American Express UK, Tesco Bank credit card, MBNA credit card. |

Sahayak itself is free. Cloud models (Claude, GPT) are optional and paid per use by their providers.

---

## 2. Install

Install **uv**, the Python tool Sahayak uses. It also installs the right Python for you:

```sh
brew install uv
# or, without Homebrew:
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Get Sahayak and install its packages:

```sh
git clone <repository-url> sahayak
cd sahayak
uv sync
```

> The Python package inside is still called `mailagent` (from the project's first name); commands use that name.

---

## 3. Set up the local AI model (Ollama)

Sahayak uses [Ollama](https://ollama.com) to run AI models on your Mac. Nothing you read or ask leaves the machine.

**Install Ollama** from [ollama.com/download](https://ollama.com/download), or with `brew install ollama`. Open it once;
it runs in the background at `http://localhost:11434`.

**Download a model.** Pick by your Mac's memory:

| Your Mac's RAM | Model | Command | Speed per email* |
|---|---|---|---|
| 16 GB | `qwen3.5:9b` | `ollama pull qwen3.5:9b` | ~2 s |
| 32 GB or more | `qwen3.5:27b` (**recommended, the default**) | `ollama pull qwen3.5:27b` | ~9 s |
| 64 GB or more | `qwen3.5:35b` | `ollama pull qwen3.5:35b` | ~11 s |

\*Measured on an Apple silicon Mac. Bigger models write better summaries, replies and insights. A question in
Ask Narada takes about a minute on the 27b model and an AI money review about 2 minutes, because they read a lot
of your data at once.

Check it works:

```sh
ollama run qwen3.5:27b "Say hello in five words"
```

If you choose a model other than `qwen3.5:27b`, select it in **Setup → AI model** and in **More model options →
Model for "Keep private" rules**, which Narada and the money features also use (see [§7](#7-ai-models-in-detail)).

---

## 4. Start Sahayak

```sh
uv run python -m mailagent
```

Open **http://127.0.0.1:8765** in your browser. Stop it with **Ctrl+C**.

While Sahayak runs, it keeps the Mac from going to sleep on mains power (the display can still sleep), so mail
checks and reminders keep working. To keep it running all the time, install it as a login service ([§8](#8-run-it-in-the-background)).

---

## 5. First-time setup

Do these in order. Steps 1–3 are needed for email; the rest are optional and can be done later.

### Step 1 · Connect a mailbox (Accounts page)

Open **Accounts** → *Add an account*, pick your provider, and sign in with an **app password**:

| Provider | How to get an app password |
|---|---|
| **Gmail** | Turn on 2-Step Verification, then open [myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords), create one named "Sahayak" and paste the 16 letters. |
| **iCloud** | [account.apple.com](https://account.apple.com) → Sign-In and Security → App-Specific Passwords. Use your …@icloud.com address. |
| **Yahoo** | Account Info → Account Security → Generate app password. |
| **mail.com** | Webmail → Settings → POP3 & IMAP → enable IMAP (may need a Premium plan). |
| **Outlook / Microsoft 365** | Microsoft is switching off password sign-in for IMAP. If the test fails, the account needs OAuth, which Sahayak doesn't support yet. |
| **Other** | Any IMAP server with SSL on port 993. |

Press **Test connection**, then **Connect account**. You can add several mailboxes. Each is read-only.

### Step 2 · Run the Setup wizard (Setup page)

Seven short steps; nothing is saved until the last one.

1. **Slack alerts.** Create an *incoming webhook* for a channel (a private channel just for you is ideal):
   [api.slack.com/apps](https://api.slack.com/apps) → **Create New App → From scratch** → **Incoming Webhooks** →
   turn on → **Add New Webhook** → pick the channel → copy the `https://hooks.slack.com/…` URL into Setup.
   **Send a test message** to check it.
2. **AI model.** Choose **Local · Qwen** (private and free) and the model you pulled, or Claude / GPT with an API key.
   Press **Test this model**.
3. **Alerts.** Which emails get an instant alert (priority 4 and above by default), *instantly* or *bundled* every
   N minutes, and the **digest times** (default `08:00,18:00`).
4. **Checks.** How often to check for mail (minutes), the most emails per check, and how many days the first check
   looks back.
5. **About you.** One or two lines such as *"Sam, engineering manager at Acme. My manager is Priya. I reply briefly
   and friendly."* This helps it judge what matters to you and write replies in your voice.
6. **Prompt** (optional). The full instructions the model gets for each email. Keep the JSON format.
7. **Review**, tick **Check my mail automatically**, and **Save setup**.

Mail is checked on that schedule from now on; press **Check mail now** on the Email page to run a check right away.

### Step 3 · Connect Narada to Slack (Narada page)

Narada is the assistant you DM in Slack: reminders, morning brief, money questions, email search and replies.
It connects *out* to Slack (Socket Mode), so your Mac needs no public address.

1. [api.slack.com/apps](https://api.slack.com/apps) → **Create New App → From a manifest** → pick your workspace.
2. Choose **YAML**, replace everything with the manifest shown on the **Narada** page (**Copy manifest**), then
   **Next → Create**.
3. **Install to Workspace → Allow.**
4. Copy two tokens into the Narada page:
   - **Bot token** (`xoxb-…`): *OAuth & Permissions → Bot User OAuth Token*.
   - **App token** (`xapp-…`): *Basic Information → App-Level Tokens → Generate Token and Scopes*, name it
     "narada", add the scope `connections:write`, **Generate**.
5. **Who may ask:** your Slack member ID (profile picture → Profile → ⋯ → **Copy member ID**). Narada only answers
   these people, and only in direct messages. If someone else writes to it, it replies with their ID so you can
   add them.
6. **Save and connect.** The status turns **Online**. Send Narada `help` in Slack.

The buttons in Narada's messages need **Interactivity**, which the manifest switches on. If you made the app another
way, turn on *Interactivity & Shortcuts* in the Slack app settings.

### Step 4 · Google Calendar (optional, Assistant page)

Two ways to connect; you need only one.

**A. Google sign-in (read and write).** Narada can read your events *and* put appointments into your calendar.
About 10 minutes, once:

1. Open [console.cloud.google.com](https://console.cloud.google.com), signed in with the Google account whose calendar
   you use. Create a project, e.g. "Sahayak".
2. **APIs & Services → Library** → search **Google Calendar API** → **Enable**.
3. **Google Auth Platform** (OAuth consent screen) → **Get started**: app name "Sahayak", your email, audience
   **External**.
4. **Audience → Publish app.** While the app is in *Testing*, Google signs you out every 7 days.
   If **Publish** is greyed out, leave it in Testing, add your own Google address under **Test users**, and
   reconnect on the Assistant page when asked.
5. **Clients → Create client** → type **Web application** → under *Authorized redirect URIs* add exactly
   `http://localhost:8765/assistant/google/callback`.
6. Paste the **Client ID** and **Client secret** on the Assistant page and press **Connect Google Calendar**.
7. Google warns "Google hasn't verified this app": it's your own app, so click **Advanced → Go to Sahayak → Continue**.

The permission is limited to events (`calendar.events`): no calendar settings or sharing. Sahayak reads your
**primary** calendar.

**B. Secret iCal address (read only).** Google Calendar on a computer → ⚙️ **Settings** → your calendar →
**Integrate calendar** → copy **Secret address in iCal format** → paste it on the Assistant page. Anyone with this
address can read your calendar, so it's kept in the Keychain. Without sign-in, appointments get an
**Add to Google Calendar** button instead.

Also on the Assistant page: the **morning brief** time (default 08:00; leave empty to turn it off).

### Step 5 · Statements (optional, Money page)

1. Download your statements as **PDFs** from your bank's website, the last 12 months for the best results.
2. Put them in the `statements/` folder inside Sahayak (or choose another folder on the Money page).
3. Within 30 seconds they're read. Each one is checked against the statement's own totals, and a file is never read twice.
   Narada sends a Slack summary and the AI review runs.

Add each new statement when it arrives every month; everything updates by itself.

**Supported:** HSBC UK current account, American Express UK, Tesco Bank credit card, MBNA credit card.
Other banks need a reader added to `mailagent/statements.py` ([§12](#12-for-developers)). A statement from an
unsupported bank shows under *Statements → couldn't use*.

### Step 6 · Rules (optional, Rules page)

Rules override the AI for chosen senders or words: **always alert**, **digest only**, **skip**, or
**keep private**, which means the email is only ever read by the local model, even when the main model is a cloud
one. To silence a whole type of email (for example promotions), use the mute buttons on the Email page.

---

## 6. Using Sahayak

### Pages

| Page | What it's for |
|---|---|
| **Home** | Everything at a glance. *Needs your attention* lists overdue reminders, card payments due, urgent email, replies to approve, top money insights, statements to add and anything not connected. Below it: tiles for email, reminders, money and calendar, the week ahead, emails to deal with, the AI money review and what's set up. The Ask box goes to Ask Narada. |
| **Email** | Every email read, sorted (Urgent, Take action, Information, Promotional) and summarised; search, filter by mailbox, dismiss, mute a type. Live status of the agents; **Check mail now** and **Send digest now**. |
| **Accounts** | Your mailboxes: add, test, pause, remove. |
| **Setup** | The setup wizard: Slack, AI model, alerts, digest, about you. |
| **Assistant** | Reminders, bills, renewals and appointments; items found in email waiting for you to confirm; what Narada remembers; companies to always/never track; calendar connection and morning brief; email replies. |
| **Ask Narada** | Chat with the assistant about your money, reminders, calendar and email, with the model of your choice. Answers can come with buttons: set a reminder, mark one done, open a page. |
| **Money** | Statements, regular payments, credit cards, renewals, spending, transactions and the AI review (see below). |
| **Rules** | Per-sender and per-word rules for the email AI. |
| **Narada** | Slack connection for Narada, plus a box to try email questions without Slack. |
| **Models** | Local models installed in Ollama, which one is loaded now, and a playground to try any model. |
| **Runs** (`/runs`) | A log of every mail check, Narada question, digest, review and alert, with full details. |

### Narada in Slack

Send Narada a direct message:

- `remind me to call mum on Sunday at 6pm` · `dentist Tuesday 10:30`
- `HSBC credit card bill £412.50 due 5 January, every month` · `car insurance renews 15 March`
- `what's due this week?` · `what's on tomorrow?` · `am I free Friday?`
- `mark HSBC paid` · `move the dentist to Friday 9am`
- `remember my car reg is AB12 CDE` · `what's my car reg?` · `forget my car reg`
- `what subscriptions do I have?` · `how much is my phone bill?` · `when is my Amex due?`
- `any email from HSBC today?`
- `reply to Priya saying Thursday works` · `reply to the Aviva email with option 1`
- `help`

**Reminders** for bills and renewals come 14, 7 and 3 days before and on the day; other reminders on the day.
"Remind me a month before" sets custom times for one item. Each reminder has **Done / 1 hour / Tomorrow** buttons,
and a repeating item moves to its next date when you mark it done.

**From your email:** while reading mail, the model picks out bills (amount and due date), renewals, appointments and
payment confirmations. Narada asks before tracking one (**Track · Always track · Not this one · Never**).
Companies you always track are added silently, and a payment confirmation closes the matching bill.

**Morning brief:** at the brief time Narada sends today's events, anything overdue, what's due in the next 7 days and
then the email digest. A brief missed by more than 4 hours (Mac off) is skipped.

**Replies, only with your approval:** Narada finds the newest matching email from the last 30 days, drafts a reply
and shows exactly what will be sent. It goes out only when you tap **Send** and confirm. It's sent from the mailbox
the email arrived in, to the original sender only, in the same thread. Drafts expire after 24 hours.

Narada never pays anything, and card numbers are cut to their last 4 digits before anything is stored.

### Money

From your statements, Sahayak shows:

- **What stands out**: cards paid only at the minimum and the interest that costs, price rises, renewals coming,
  spending spikes, and how much is left each month after regular payments.
- **Regular payments**: direct debits, standing orders and repeating card payments (subscriptions, phone, internet,
  energy, council tax, insurance, loans), with price changes, next date and monthly/yearly totals.
  **🔔 Remind me** on any of them adds it to Narada's reminders.
- **Credit cards**: balance, limit, payment due, what actually leaves your bank by Direct Debit and what stays on
  the card, interest next month, 0% offers and when they end, annual fee date. These always get reminders.
- **Cash flow** by month, a 12-month **renewals** calendar, **spending** by category and top payees, and a searchable
  **transactions** explorer. Categories can be changed per payee.
- **🧠 AI review**: code first finds anything unusual (possible duplicate charges, one-off big charges, new payees,
  interest and fees by card, cash taken on credit cards, payments that stopped). Then the model you pick turns it
  into 4–10 ranked insights. Each one names the amounts and dates it's based on, has a yearly saving where that can be
  worked out, and a button. It runs by itself with the local model when new statements arrive. Savings are estimates:
  check them before acting.
- **🙈 Private payees**: mark any payee private, and it shows as "Private payment #XXXX" everywhere: on the page, in
  reminders, in Slack and in what is sent to AI models. Adult, dating and betting sites are private by default.
  The real names are only listed behind *Show the real names* under Statements.

Everything except the AI review and Ask Narada is plain code on your Mac: no model and no network.

### Ask Narada (in the app)

Ask in plain words: *"When is my MBNA payment due and how much goes out?"*, *"Which subscriptions went up?"*,
*"When was the balance transfer taken and is it still running?"*, *"Any important emails this week?"*.
Answers come only from what Sahayak already has: statements, regular payments, card history and 0% offers,
reminders, remembered facts, your calendar, and the last 14 days of email summaries. Pick the model at the top.
The chat is kept only in that browser tab.

---

## 7. AI models in detail

Sahayak talks to models through [LiteLLM](https://docs.litellm.ai). A model name starts with its provider:

| Provider | Model name looks like | Needs |
|---|---|---|
| Local (Ollama) | `ollama_chat/qwen3.5:27b` | Ollama running, the model pulled |
| Claude (Anthropic) | `anthropic/claude-sonnet-5-5` | An Anthropic API key (Setup) |
| GPT (OpenAI) | `openai/<model>` (**Load my models** in Setup lists yours) | An OpenAI API key (Setup) |

**Which model does what**

| Setting (Setup → AI model) | Used for | Default |
|---|---|---|
| **Model** | Reading and summarising each email; email questions to Narada | `ollama_chat/qwen3.5:27b` |
| **Model for "Keep private" rules** (`local_model`) | Emails matching a *Keep private* rule, **all of Narada's assistant work** (reminders, money questions, reply drafts), and the automatic AI review | `ollama_chat/qwen3.5:27b` |
| **Fallback** (optional) | Used if the main model fails | none |
| **Ask Narada / AI review** pickers | Your choice each time; local models first, then Claude if a key is set | the local model |

Keep `local_model` a local model: that keeps your reminders, money and replies on your Mac even if you choose a
cloud model for email.

**Ollama options** (Setup → *More model options*):

- **Ollama URL**, default `http://localhost:11434`. To use a stronger machine on your network, run Ollama there
  with `OLLAMA_HOST=0.0.0.0 ollama serve` and put `http://<that-machine>:11434` here.
- **Ollama context length**, default `16384` tokens. This is how much text the model reads at once. Ask Narada and
  the AI review send about 10,000 tokens, so don't go below 16384. Raise it to 32768 if you have lots of
  statements and memory to spare.
- **Let local models "think" first**: about 10× slower and rarely better for email. Leave it off.

**What a cloud model receives:** the full text of each email it reads (except *Keep private* senders); for Ask
Narada and the AI review, your statement summaries, transactions from the last 45 days, reminders, calendar and
email summaries, with private payees masked and only the last 4 digits of card numbers.

**Models page:** see what's installed and loaded, and try any model in the playground. Install new local models
with `ollama pull <name>`; they appear in Setup's list.

---

## 8. Run it in the background

Install Sahayak as a macOS login service: it starts when you log in and restarts if it crashes.

```sh
uv sync                      # once, if you haven't
scripts/service.sh install   # stop any copy you started by hand first (Ctrl+C)
```

| Command | Does |
|---|---|
| `scripts/service.sh status` | Is it running? |
| `scripts/service.sh restart` | Restart, e.g. after updating |
| `scripts/service.sh log` | Follow the log (`~/Library/Logs/mailagent.log`) |
| `scripts/service.sh uninstall` | Remove the service |

**Updating:** `git pull && uv sync && scripts/service.sh restart`. Your data and settings are kept.

---

## 9. Where your data is stored

Everything stays on your Mac.

| What | Where |
|---|---|
| Emails read (sender, subject, AI summary; not the full text), reminders, remembered facts, reply drafts, statements' transactions, your choices, settings, run logs | `mailagent.db` (SQLite) in the Sahayak folder |
| Mail app passwords, Slack webhook and tokens, Claude/OpenAI keys, Google calendar link and sign-in | macOS **Keychain**, under the name `mailagent` (see them in the Keychain Access app) |
| Your statement PDFs | `statements/` (or the folder you chose) |

- `mailagent.db*` and `statements/` are in `.gitignore`, so they are never committed.
- **Backup:** copy `mailagent.db` while Sahayak is stopped, or run `sqlite3 mailagent.db ".backup backup.db"` while
  it runs. Keychain items are covered by your Mac's own backups.
- **Encryption:** the database file isn't encrypted itself. Turn on **FileVault** (System Settings → Privacy &
  Security) so the disk is.
- The web app only listens on `127.0.0.1`, so other devices can't open it, and it blocks form posts from other
  websites.
- **Copies outside your Mac:** Slack messages you are sent; Google Calendar events Narada adds; and anything sent to a
  cloud model if you choose one.
- **Starting over:** stop Sahayak, delete `mailagent.db*`, and remove the `mailagent` items in Keychain Access.

---

## 10. Settings reference

Most settings are in **Setup**; these are the defaults.

| Setting | Default | Meaning |
|---|---|---|
| Check for new mail every | 5 min | How often mailboxes are checked |
| Most emails per check | 20 | Caps a single check |
| First check looks back | 1 day | For a newly connected mailbox |
| Instant alert for | priority 4+ | 5 = urgent today, 4 = needs action soon, 3 = worth reading, 2 = FYI, 1 = noise |
| How alerts reach Slack | Instantly | Or bundled every 30 min |
| Digest times | 08:00, 18:00 | 24-hour, comma separated |
| Reminder days | 14, 7, 3 | Days before a bill or renewal (plus on the day) |
| Reminder hour | 9 | Time for date-only reminders |
| Morning brief | 08:00 | Assistant page; empty = off. Replaces the digest at that time |
| Statements folder | `statements/` | Money page |
| Model / local model | `ollama_chat/qwen3.5:27b` | See [§7](#7-ai-models-in-detail) |
| Ollama URL / context | `http://localhost:11434` / 16384 | See [§7](#7-ai-models-in-detail) |

---

## 11. Troubleshooting

| Problem | Try this |
|---|---|
| **The page doesn't open** | Is Sahayak running? `scripts/service.sh status`, or start it with `uv run python -m mailagent`. "Port 8765 in use" means another copy is already running. |
| **Model test fails / "connection refused"** | Open the Ollama app, or run `ollama serve`. Check `ollama list` shows the model, and that Setup uses the same name with the `ollama_chat/` prefix. |
| **Very slow answers** | Use a smaller model (`qwen3.5:9b`), make sure no other big model is loaded (Models page), and leave "think" off. |
| **"Context" errors or answers that miss things** | Raise *Ollama context length* to 32768. |
| **Mailbox test fails** | Use an app password, not your normal password; for Gmail, 2-Step Verification must be on. Outlook may not allow IMAP passwords any more. |
| **No Slack alerts** | Send a test message in Setup. Check the email's priority reaches your alert level, and that a Rule or mute isn't hiding it (Email → Ignored). |
| **Narada is offline** | Narada page: both tokens saved? The app token needs `connections:write`. Look at the error shown there and at `scripts/service.sh log`. |
| **Narada doesn't answer me** | Add your Slack member ID under *Who may ask*. Narada only answers direct messages. |
| **Slack buttons do nothing** | Turn on *Interactivity* in the Slack app (paste the manifest again). |
| **Calendar "sign-in expired"** | Reconnect on the Assistant page. This happens every 7 days while the Google app is in *Testing* ([§5 step 4](#step-4--google-calendar-optional-assistant-page)). |
| **Calendar shows nothing** | Only the primary calendar is read. Check the Assistant page for an error. |
| **A statement isn't read** | Money → Statements → *couldn't use* says why. Only the supported banks can be read, and the file must be the bank's own PDF, not a scan. |
| **A payment is in the wrong category** | Change the category on its row on the Money page; it applies to that payee everywhere. |
| **Anything else** | The **Runs** page (`/runs`) has a log of every check, question and review; `scripts/service.sh log` has the rest. |

---

## 12. For developers

```sh
uv run pytest -q          # tests use made-up data and a temporary database, never your real one
```

| File | What's in it |
|---|---|
| `mailagent/__main__.py` | Starts the web server on 127.0.0.1:8765 |
| `mailagent/web.py` | FastAPI routes for every page |
| `mailagent/agent.py` | Mail checks (IMAP), the email model call, Slack alerts and digests, model helpers |
| `mailagent/narada.py` | The Slack bot (Socket Mode) and email search |
| `mailagent/assistant.py` | Reminders, memory, calendar questions, replies, the morning brief, the background loop |
| `mailagent/gcal.py` | Google Calendar: iCal reading, Google sign-in, events |
| `mailagent/outbox.py` | Sending approved replies over SMTP |
| `mailagent/statements.py` | Statement PDF readers, one per bank |
| `mailagent/money.py` | Regular payments, cards, spending, reminders, the Money page data |
| `mailagent/ask.py` | Ask Narada: the facts sent to the model and the checked actions |
| `mailagent/review.py` | The AI money review and its anomaly checks |
| `mailagent/db.py` | SQLite schema and migrations, settings, Keychain secrets |
| `mailagent/templates/` | The pages (Jinja2) |
| `scripts/service.sh` | The macOS login service |

**Adding a bank:** write a reader in `statements.py` that turns the PDF text into the account name, statement period,
transactions (positive = money out) and the statement's own totals, add it to `BANKS`, and add a test with made-up
text like the ones in `tests/test_money.py`. A statement is only used if its transactions add up to its totals.
