"""Sending email replies over SMTP with the account's app password. Only called after the user taps Send in Slack."""
import email.utils
import re
import smtplib
from email.message import EmailMessage

from .agent import SSL_CTX
from .db import get_secret

# IMAP server -> (SMTP server, port). 465 = TLS from the start, 587 = STARTTLS.
SMTP = {
    "imap.gmail.com": ("smtp.gmail.com", 465),
    "imap.mail.me.com": ("smtp.mail.me.com", 587),
    "imap.mail.com": ("smtp.mail.com", 587),
    "imap.mail.yahoo.com": ("smtp.mail.yahoo.com", 465),
    "outlook.office365.com": ("smtp.office365.com", 587),
}
NO_REPLY = re.compile(r"no-?reply|do-?not-?reply|notifications?@|mailer-daemon", re.I)


def smtp_server(imap_host):
    # shortcut: unknown providers guess smtp.<domain>:587; add an SMTP field to the account if one needs another.
    return SMTP.get(imap_host) or (re.sub(r"^imap\d*\.", "smtp.", imap_host), 587)


def reply_subject(subject):
    subject = (subject or "").strip()
    return subject if re.match(r"(?i)re\s*:", subject) else f"Re: {subject}"


def build_reply(acct, to, subject, body, in_reply_to=""):
    msg = EmailMessage()
    msg["From"] = acct["imap_user"]
    msg["To"] = to
    msg["Subject"] = reply_subject(subject)
    msg["Date"] = email.utils.formatdate(localtime=True)
    msg["Message-ID"] = email.utils.make_msgid(domain=acct["imap_user"].split("@")[-1])
    if in_reply_to.startswith("<"):  # keeps the reply in the same thread in the recipient's mail app
        msg["In-Reply-To"] = msg["References"] = in_reply_to
    msg.set_content(body)
    return msg


def send(acct, msg, password=None):
    password = password or get_secret(f"imap_password:{acct['id']}")
    if not password:
        raise RuntimeError(f"No password saved for {acct['imap_user']} (Accounts page)")
    host, port = smtp_server(acct["imap_host"])
    if port == 465:
        server = smtplib.SMTP_SSL(host, port, context=SSL_CTX, timeout=60)
    else:
        server = smtplib.SMTP(host, port, timeout=60)
        server.starttls(context=SSL_CTX)
    with server:
        server.login(acct["imap_user"], password)
        server.send_message(msg)
