"""The firm's Gmail: one function that sends, and reading the answers.

`send` sends only what `queue` put on its way (since 22 Dec 2026 the bot does that by itself after a Go ahead), and
unless PIPELINE=live every email goes to our own address. An email is never sent twice: when it is unclear whether one
went out, Gmail's Sent folder decides.
"""
from __future__ import annotations

import email
import email.policy
import imaplib
import os
import re
import smtplib
from contextlib import contextmanager
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid, parseaddr

from gembot import cases, oem
from gembot.cases import Wait

FIELDS = "FROM SUBJECT MESSAGE-ID IN-REPLY-TO REFERENCES AUTO-SUBMITTED X-AUTOREPLY PRECEDENCE X-FAILED-RECIPIENTS CONTENT-TYPE DATE"
MAX_MAIL = 40 * 1024 * 1024
LOGO_BYTES = 80 * 1024  # a smaller picture is a logo; a scanned letter is bigger


class Refused(Exception):
    """Gmail or the other side said no: the email did not go out."""


class Unsure(Exception):
    """The line broke while sending, and the email is not in Sent."""


def us() -> str:
    return os.environ.get("AK_GMAIL", "").strip().lower()


def enabled() -> bool:
    return bool(us() and os.environ.get("AK_GMAIL_APP_PASSWORD"))


def live() -> bool:
    return os.environ.get("PIPELINE", "").lower() == "live"


def _password() -> str:
    return os.environ["AK_GMAIL_APP_PASSWORD"].replace(" ", "")  # Google shows it in groups of four


def _signed_out() -> Wait:
    return Wait("Gmail sign-in refused", 720, "🔑 Gmail refuses the app password, so I can't send or read OEM emails. "
                                              "Please make a new one and put it in .env as AK_GMAIL_APP_PASSWORD.")


def own_ids(row: dict) -> list:
    """The Message-ID of the request and of its reminders."""
    return [row["message_id"]] + [f"<r{n}.{row['message_id'][1:]}" for n in (1, 2)] if row["message_id"] else []


# ── sending ─────────────────────────────────────────────────────────────────
def queue(row: dict, by: str) -> bool:
    """Put one draft on its way. False if it is no longer that draft (sent, edited or skipped meanwhile)."""
    if not cases.change_request(row["id"], ("draft",), {"draft_version": row["draft_version"]}, status="sending", test_mode=not live(),
                                message_id=make_msgid("gembot", us().split("@")[1])):
        return False
    cases.log(row["case_id"], by, what="send", request=row["id"], version=row["draft_version"])
    cases.enqueue(row["case_id"], "mail", f"{row['id']}", request=row["id"], n=0)
    return True


def send(request_id: int, n: int = 0, again: bool = False) -> str:
    """Send a request (n=0) or its n-th reminder. -> the address it went to.
    `again`: an earlier try was cut off, so look in Sent before anything else."""
    row = cases.request(request_id)
    tapped = row["status"] == "sending" if n == 0 else row["status"] == "sent" and row["reminders"] == n
    if not tapped or not row["message_id"]:
        raise Refused("this email was not put on its way")
    to = row["email"] if live() and not row["test_mode"] else us()
    mid, firm = own_ids(row)[n], oem.firm()
    m = EmailMessage()
    m["From"], m["To"] = formataddr((firm["name"], us())), to
    m["Subject"] = ("" if to == row["email"] else f"[TEST, meant for {row['email']}] ") + oem.subject(row, n)
    m["Date"], m["Message-ID"] = formatdate(localtime=True), mid
    if n:
        m["In-Reply-To"] = m["References"] = row["message_id"]
    m.set_content(oem.reminder(row, firm, n) if n else row["body"])
    if again and in_sent(mid):
        return to
    if again:
        raise Unsure
    _deliver(m, to)
    return to


def answer(row: dict, message, body: str) -> str:
    """Our answer to their email, as a reply to all: to the sender (or their Reply-To), the others on it copied.
    Sent once (never retried). -> the addresses it went to, comma-separated."""
    to, cc = reply_all(message, row["email"])
    test = not live() or row["test_mode"]
    m = EmailMessage()
    m["From"], m["To"] = formataddr((oem.firm()["name"], us())), us() if test else to
    if cc and not test:
        m["Cc"] = ", ".join(cc)
    m["Subject"] = (f"[TEST, meant for {', '.join([to, *cc])}] " if test else "") + "Re: " + oem.subject(row)
    m["Date"], m["Message-ID"] = formatdate(localtime=True), make_msgid("gembot", us().split("@")[1])
    m["In-Reply-To"] = str(message.get("Message-ID") or row["message_id"])
    m["References"] = f"{row['message_id']} {m['In-Reply-To']}".strip()
    m.set_content(body)
    sent_to = [us()] if test else [to, *cc]
    _deliver(m, sent_to)
    return ", ".join(sent_to)


def reply_all(message, fallback: str) -> "tuple[str, list]":
    """-> (to, cc) as a mail program's Reply all: never ourselves, nobody twice, at most 10 copied."""
    from email.utils import getaddresses
    def addrs(*names):
        return [a.lower() for _, a in getaddresses([str(message.get(n) or "") for n in names]) if oem.EMAIL.fullmatch(a or "")]
    to = next(iter(addrs("Reply-To") or addrs("From")), fallback.lower())
    cc = []
    for a in addrs("To", "Cc"):
        if a not in (to, us().lower()) and a not in cc:
            cc.append(a)
    return to, cc[:10]


def _deliver(m: EmailMessage, to: "str | list") -> None:
    mid = m["Message-ID"]
    try:
        s = smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60)
    except OSError as e:
        raise Wait(f"Gmail unreachable ({e.__class__.__name__})", 10) from None
    try:
        try:
            s.login(us(), _password())
        except smtplib.SMTPAuthenticationError:
            raise _signed_out() from None
        except (smtplib.SMTPException, OSError) as e:
            raise Wait(f"Gmail unreachable ({e.__class__.__name__})", 10) from None
        try:
            s.send_message(m, us(), [to] if isinstance(to, str) else to)
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPResponseException) as e:  # an answer, so it did not go out
            raise Refused(f"Gmail did not accept it ({getattr(e, 'smtp_code', 'address refused')})") from None
        except (smtplib.SMTPException, OSError):
            if not in_sent(mid):
                raise Unsure from None
    finally:
        s.close()


# ── reading ─────────────────────────────────────────────────────────────────
@contextmanager
def _inbox():
    try:
        box = imaplib.IMAP4_SSL("imap.gmail.com", timeout=60)
    except OSError as e:
        raise Wait(f"Gmail unreachable ({e.__class__.__name__})", 10) from None
    try:
        try:
            box.login(us(), _password())
        except imaplib.IMAP4.error:
            raise _signed_out() from None
        yield box
    except (imaplib.IMAP4.error, OSError) as e:
        raise Wait(f"Gmail unreachable ({e.__class__.__name__})", 10) from None
    finally:
        try:
            box.logout()
        except (imaplib.IMAP4.error, OSError):
            pass


def _open(box, flag: str) -> None:
    """Select a folder by what it is for: its name depends on the account's language. Read-only, nothing gets marked as read."""
    name = "INBOX"
    if flag != "INBOX":
        lines = [x.decode("utf-8", "replace") for x in box.list()[1] if x]
        name = next((re.search(r'("[^"]*"|\S+)$', x).group(1) for x in lines if flag in x), None)
        if not name:
            raise imaplib.IMAP4.error(f"no {flag} folder")
    if box.select(name, readonly=True)[0] != "OK":
        raise imaplib.IMAP4.error("folder not opened")


def in_sent(message_id: str) -> bool:
    with _inbox() as box:
        _open(box, "\\Sent")
        return bool(box.uid("SEARCH", "HEADER", "Message-ID", f'"{message_id}"')[1][0])


def answers(rows: list, known: set) -> "list[tuple]":
    """-> [(request, kind, message)] for new mail about these requests; kind = reply | auto | bounce | maybe.
    Of all other mail only the header lines in FIELDS are looked at, and nothing is kept."""
    since = min(datetime.fromisoformat(r["sent_at"]) for r in rows if r["sent_at"])
    out = []
    with _inbox() as box:
        for folder in ("INBOX", "\\Junk"):
            _open(box, folder)
            uids = box.uid("SEARCH", "SINCE", f"{since:%d}-{'Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split()[since.month - 1]}-{since:%Y}")[1][0].split()
            for i in range(0, len(uids), 200):
                for part in box.uid("FETCH", b",".join(uids[i:i + 200]).decode(), f"(UID BODY.PEEK[HEADER.FIELDS ({FIELDS})])")[1]:
                    if not isinstance(part, tuple):
                        continue
                    uid = re.search(rb"UID (\d+)", part[0]).group(1).decode()
                    head = email.message_from_bytes(part[1], policy=email.policy.default)
                    mid = _h(head, "Message-ID") or f"{folder}-{uid}"
                    hit = None if mid in known else match(head, rows)
                    if hit:
                        known.add(mid)
                        size = box.uid("FETCH", uid, "(RFC822.SIZE)")[1][0]
                        whole = int(re.search(rb"SIZE (\d+)", size).group(1)) <= MAX_MAIL
                        raw = box.uid("FETCH", uid, "(BODY.PEEK[])")[1][0][1] if whole else part[1]
                        out.append((*hit, mid, email.message_from_bytes(raw, policy=email.policy.default)))
    return out


def _h(m, name: str) -> str:
    try:
        return str(m.get(name) or "").strip()
    except Exception:  # noqa: BLE001 - a malformed header of somebody's mail
        return ""


def match(head, rows: list) -> "tuple | None":
    """Which request a mail answers: by its thread, else by our reference, else 'maybe' by the sender's address."""
    ids = set(re.findall(r"<[^<>\s]+>", f"{_h(head, 'In-Reply-To')} {_h(head, 'References')}"))
    ref = re.search(r"\[Ref GB-(\d+)\]", _h(head, "Subject"))
    sender = parseaddr(_h(head, "From"))[1].lower()
    for r in rows:
        if _h(head, "Message-ID") in own_ids(r) or (sender == us() and not r["test_mode"]):
            continue  # our own email
        if ids & set(own_ids(r)) or (ref and int(ref.group(1)) == r["id"]):
            return r, _kind(head, sender)
    for r in rows:
        theirs = r["email"].split("@")[1]
        if sender == r["email"] or (theirs not in oem.FREE and sender.endswith(f"@{theirs}")):
            return r, "maybe"
    return None


def _kind(head, sender: str) -> str:
    if re.match(r"(mailer-daemon|postmaster)@", sender) or _h(head, "X-Failed-Recipients") or "delivery-status" in _h(head, "Content-Type"):
        return "bounce"
    auto = _h(head, "Auto-Submitted").lower()
    if (auto and auto != "no") or _h(head, "X-Autoreply") or _h(head, "Precedence").lower() == "auto_reply" \
            or re.match(r"(auto(matic)?[ -]?reply|out of (the )?office)", _h(head, "Subject"), re.I):
        return "auto"
    return "reply"


def text_of(m) -> str:
    """The new words of an email, without the quoted earlier ones."""
    from gembot.gem_files import text_of as plain
    try:
        part = m.get_body(preferencelist=("plain", "html"))
        text = part.get_content() if part else ""
        text = plain(text) if part and part.get_content_type() == "text/html" else text
    except Exception:  # noqa: BLE001 - unknown charset or broken parts
        return "(the text could not be read - open it in Gmail)"
    text = re.split(r"\n\s*(?:On .{5,200}wrote:|-{3,} ?(?:Original Message|Our earlier email)|From: .+\nSent: )", "\n" + text, maxsplit=1, flags=re.S)[0]
    return "\n".join(x for x in text.splitlines() if not x.startswith(">")).strip()


def attachments(m) -> list:
    """-> [(name, bytes)], without the logos of a signature: pictures shown in the text, or small ones."""
    out = []
    for part in m.iter_attachments():
        data = part.get_payload(decode=True)
        picture = part.get_content_maintype() == "image"
        if picture and (part.get_content_disposition() == "inline" or part.get("Content-ID") or len(data or b"") < LOGO_BYTES):
            continue
        if data:
            out.append((os.path.basename((part.get_filename() or "attachment").replace("\\", "/"))[-100:], data))
    return out[:15]
