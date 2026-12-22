"""Button + command listener (long polling; run it as a service on the Pi).

    .venv/bin/python bot.py

Buttons on each bid card:  ⭐ Watch · ⏭ Skip · 📄 PDF  (and 🚀 Go ahead on a watched bid, when PIPELINE is on)
Commands:  /watching  - list bids you starred      /help
           /tracker   - open cases                 /case 3 | GeM bid number | GeM document link
           /oem 3 name@company.com Company Name   - ask one more company for a bid
Only answers the chat id in TELEGRAM_CHAT_ID; everyone else is ignored.
"""
from __future__ import annotations

import html
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import make_msgid
from pathlib import Path

import requests
from dotenv import load_dotenv

from gembot import pdf as pdftools
from gembot import casecard, cases, deep_read, drive, forms, mailer, oem, state, store
from gembot.cards import case_lines, keyboard, question_message, request_card, request_lines, request_tag, tg, tracker_messages
from gembot.sources import iitism

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN") or sys.exit("TELEGRAM_BOT_TOKEN not set")
CHAT = str(os.environ.get("TELEGRAM_CHAT_ID") or sys.exit("TELEGRAM_CHAT_ID not set"))
UA = os.environ.get("HTTP_USER_AGENT", "GemBot/0.1")


PDF_WORKERS = ThreadPoolExecutor(max_workers=2)  # uploads run here so taps never queue behind them
ACK_WORKERS = ThreadPoolExecutor(max_workers=4)
CASE_WORKERS = ThreadPoolExecutor(max_workers=1)  # one at a time: keeps GeM requests single file
PDF_REPEAT_SECONDS = 300  # a second PDF tap on the same bid within this window is ignored
_pdf_last: dict[str, float] = {}


def _ack(q: dict, text: str) -> None:
    """The little toast on a tap, sent in the background with a short timeout: it must never hold up
    the next tap, and Telegram expires it after ~15 s anyway."""
    def go():
        try:
            requests.post(f"https://api.telegram.org/bot{TOKEN}/answerCallbackQuery",
                          data={"callback_query_id": q["id"], "text": text}, timeout=8)
        except Exception as e:  # noqa: BLE001 - never put the token-bearing URL in the log
            print(f"  (toast skipped: {e.__class__.__name__})", flush=True)
    ACK_WORKERS.submit(go)


def on_button(q: dict) -> None:
    action, _, sid = q.get("data", "").partition(":")
    if action == "c":
        on_case_button(q, *sid.partition(":")[::2])
        return
    if action == "o":
        on_request_button(q, *sid.split(":"))
        return
    st = state.load()
    bid = st["bids"].get(sid)
    print(f"tap {action}:{sid} {(bid or {}).get('key', '?')} {(bid or {}).get('title', '')[:50]}", flush=True)
    if not bid:
        _ack(q, "Bid not found (older than the store)")
        return
    msg = q.get("message", {})
    if action in ("w", "s"):
        new = {"w": "watch", "s": "skip"}[action]
        with state.edit() as st:
            bid = st["bids"][sid]
            bid["status"] = "new" if bid.get("status") == new else new  # tap again to undo
        try:
            store.set_status(bid.get("key", ""), bid["status"])
        except Exception as e:  # noqa: BLE001 - the chat still works if Supabase is down
            print("supabase status sync failed:", e, flush=True)
        _ack(q, {"watch": "Added to watch list ⭐", "skip": "Skipped", "new": "Undone"}[bid["status"]])
        tg(TOKEN, "editMessageReplyMarkup", chat_id=CHAT, message_id=msg.get("message_id"),
           reply_markup=keyboard(sid, bid["status"]))
    elif action == "p":
        now = time.time()
        if now - _pdf_last.get(sid, 0) < PDF_REPEAT_SECONDS:
            _ack(q, "Already sent – scroll down for the PDF")
            print("  repeat tap ignored", flush=True)
            return
        _pdf_last[sid] = now
        _ack(q, "Sending the document…")
        PDF_WORKERS.submit(send_pdf, sid, dict(bid), msg.get("message_id"))
    elif action == "g":
        if not cases.enabled():
            _ack(q, "The bid pipeline is switched off")
            return
        _ack(q, "Opening the case…")
        CASE_WORKERS.submit(case_task, msg.get("message_id"), lambda: open_case(cases.from_card(sid, st["bids"])))


def on_case_button(q: dict, verb: str, case_id: str) -> None:
    print(f"tap case {case_id} {verb}", flush=True)
    if not cases.enabled():
        _ack(q, "The bid pipeline is switched off")
        return
    _ack(q, "On it…")
    CASE_WORKERS.submit(case_task, q.get("message", {}).get("message_id"), lambda: case_action(verb, int(case_id)), int(case_id))


def case_action(verb: str, case_id: int) -> list[str]:
    """What a button on a case message does. The message may be old, so the case's state decides, not the button."""
    case = cases.find("id", case_id)
    if case and verb == "show":  # the card again, at the bottom of the chat
        casecard.sync(case_id, new=True)
        return []
    if case and verb == "details":
        return details(case)
    if not case or case["state"] in cases.CLOSED:
        return show_case(case_id, "This case is closed" if case else "")
    if verb == "emails":
        rows = cases.requests(case_id)
        return [_card(r) for r in rows if r["status"] == "draft"] + [
            (f"❓ Did the email to <b>{html.escape(r['oem'][:80])}</b> go out? Please look in Gmail's Sent folder.",
             [("It was sent", f"o:sent:{r['id']}:{r['draft_version']}"), ("Make it a draft again", f"o:again:{r['id']}:{r['draft_version']}")])
            for r in rows if r["status"] == "unsure"] or ["No email is waiting for you."]
    if verb == "answers":
        return [(f"📬 Answer from <b>{html.escape(r['oem'][:80])}</b>:\n\n" + html.escape((r["reply"] or {}).get("text", "")[:1800] or "(only what is attached)"),
                 [("✅ Letter received", f"o:received:{r['id']}:0"), ("❌ They refused", f"o:refused:{r['id']}:0")])
                for r in cases.requests(case_id) if r["status"] == "replied"] or ["No answer is waiting for you."]
    if verb == "questions" and case["state"] in cases.FILLING:
        sheets, said = forms.sheets(case), forms.answers(case_id)
        open_ = [q for q in forms.questions(sheets) if q["key"] not in said]
        return [question_message(case, open_, forms.version(sheets))] if open_ else ["No question is open."]
    if verb == "collect":
        return ["🔄 Fetching the bid's files again." if cases.enqueue(case_id, "collect") else "Already working on it."]
    if verb == "drive":
        return ["📁 Saving the files to Drive again." if cases.enqueue(case_id, "drive") else "Already working on it."]
    if verb == "read" and case["state"] == "reading":
        return ["🔎 Reading the documents again." if cases.enqueue(case_id, "read") else "Already working on it."]
    if verb == "oem" and case["state"] == "needs_oem":
        return ["🔍 Looking for companies. This takes a few minutes." if cases.enqueue(case_id, "oem") else "Already working on it."]
    if verb == "forms" and case["state"] in cases.FILLING:
        return ["📝 Filling in the forms." if cases.enqueue(case_id, "forms") else "Already working on it."]
    if verb.startswith("sign-") and case["state"] in cases.FILLING:
        version = verb.split("-", 1)[1]
        if version != forms.version(forms.sheets(case), forms.answers(case_id)):
            return ["✋ The forms have changed since that message. Please use the newest one."]
        if not cases.enqueue(case_id, "forms", sign=version):
            return ["Still busy with the forms. Please tap again in a minute."]
        cases.log(case_id, "tap", what="sign", version=version)
        return ["✍️ Signing and stamping…"]
    if verb == "go" and case["state"] == "blocked" and cases.move(
            case_id, ("blocked",), case["blocker"]["next"], override_at=datetime.now(timezone.utc).isoformat()):
        if case["blocker"]["next"] == "needs_oem" and not cases.requests(case_id):
            cases.enqueue(case_id, "oem")
        cases.enqueue(case_id, "forms")
        return show_case(case_id, "▶️ Going on despite the blocker")
    if verb == "drop" and cases.move(case_id, (case["state"],), "dropped"):
        return [f"🗑 Case {case_id} dropped. To open it again, tap 🚀 Go ahead on its card or send its GeM link with /case."]
    return show_case(case_id, "That button is out of date")


def details(case: dict) -> list:
    """The full list of requirements as a file, the rest as a message."""
    look = casecard.look(case["id"])
    if look["read"]:
        name = f"{case['bid_ref'].replace('/', '_').replace(':', '_')}_requirements.txt"
        tg(TOKEN, "sendDocument", chat_id=CHAT, caption="Every requirement with its quote and page",
           files={"document": (name, deep_read.as_text(case, look["read"]).encode(), "text/plain")})
    return [casecard.details(look)]


def case_task(reply_to, work, case_id=None) -> None:
    """Run one case request and answer with its messages - or with what went wrong, never in silence.
    case_id (or a function giving it): the case whose card is brought in line afterwards."""
    try:
        texts = work()
    except cases.NotABid as e:
        texts = [f"⚠️ {html.escape(str(e))}"]
    except Exception as e:  # noqa: BLE001
        print(f"  case request failed: {e.__class__.__name__}: {str(e)[:80]}", flush=True)
        texts = ["⚠️ That didn't go through (Supabase or GeM did not answer). Please try again – repeating it is safe."]
    for text in texts:
        text, buttons = text if isinstance(text, tuple) else (text, None)
        markup = {"force_reply": True} if buttons == "reply" else {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in buttons or []]]}
        try:
            tg(TOKEN, "sendMessage", chat_id=CHAT, text=text, **({"reply_markup": json.dumps(markup)} if buttons else {}), parse_mode="HTML", disable_web_page_preview="true",
               **({"reply_to_message_id": reply_to, "allow_sending_without_reply": "true"} if reply_to else {}))
        except Exception as e:  # noqa: BLE001
            print(f"  case answer not sent: {e.__class__.__name__}", flush=True)
    try:
        if case_id is not None:
            casecard.sync(case_id() if callable(case_id) else case_id)
    except Exception as e:  # noqa: BLE001 - the worker's next round puts the card right
        print(f"  card not updated: {e.__class__.__name__}", flush=True)


# ── emails to OEMs ──────────────────────────────────────────────────────────
MAX_BODY = 2500  # so the whole email always fits in one message with its Send button
HOW_TO_EDIT = ("Reply to <b>this</b> message with the new text of the email ({tag}).\n"
               "To change the address or subject, start with a line <code>To: name@company.com</code> or <code>Subject: …</code>. "
               "With only such lines, the text stays as it is.")


def on_request_button(q: dict, verb: str, request_id: str, version: str) -> None:
    print(f"tap request {request_id} {verb}", flush=True)
    if not cases.enabled():
        _ack(q, "The bid pipeline is switched off")
        return
    _ack(q, "On it…")
    CASE_WORKERS.submit(case_task, q.get("message", {}).get("message_id"), lambda: request_action(verb, int(request_id), int(version)),
                        lambda: cases.request(int(request_id))["case_id"])


def _card(row: dict) -> tuple:
    return request_card(row, oem.subject(row), "" if mailer.live() else mailer.us() or "your own address", row["email"].split("@")[1] in oem.FREE)


def request_action(verb: str, rid: int, v: int) -> list:
    """v = the draft version or reminder number the button was made for: an old button does nothing."""
    row = cases.request(rid)
    case = cases.find("id", row["case_id"])
    name, cid, now = html.escape(row["oem"][:80]), case["id"], cases.now()
    if case["state"] in cases.CLOSED:
        return show_case(cid, "This case is closed")
    if verb in ("send", "remind") and not mailer.enabled():
        return ["🔑 Gmail is not set up yet: AK_GMAIL and AK_GMAIL_APP_PASSWORD are missing in .env. The draft is kept."]
    if verb == "send" and cases.change_request(rid, ("draft",), {"draft_version": v}, status="sending", test_mode=not mailer.live(),
                                               message_id=make_msgid("gembot", mailer.us().split("@")[1])):
        cases.log(cid, "tap", what="send", request=rid, version=v)
        cases.enqueue(cid, "mail", f"{rid}", request=rid, n=0)
        return [f"📤 Sending to {name}…"]
    if verb == "remind" and cases.change_request(rid, ("sent",), {"reminders": v - 1}, reminders=v, last_reminder_at=now):
        cases.log(cid, "tap", what="remind", request=rid, n=v)
        cases.enqueue(cid, "mail", f"{rid}-{v}", request=rid, n=v)
        return [f"🔔 Sending the reminder to {name}…"]
    if verb == "edit" and row["status"] == "draft" and row["draft_version"] == v:
        return [(HOW_TO_EDIT.format(tag=request_tag(row)), "reply")]
    if verb == "skip" and cases.change_request(rid, ("draft",), {"draft_version": v}, status="skipped"):
        return [(f"⏭ {name} skipped.", [("🔍 Find others", f"c:oem:{cid}")])]
    if verb == "again" and (new := cases.change_request(rid, ("unsure",), {"draft_version": v}, status="draft", draft_version=v + 1)):
        return [_card(new)]
    if verb == "sent" and cases.change_request(rid, ("unsure",), {"draft_version": v}, status="sent", sent_at=now):
        oem.remind_later(row, 1)
        return [f"✉️ Noted as sent to {name}. I watch for the answer."]
    if verb == "received" and cases.change_request(rid, ("sent", "replied"), status="received"):
        if cases.move(cid, ("needs_oem",), "preparing"):
            cases.enqueue(cid, "forms")
        return show_case(cid, f"✅ Letter of {name} received")
    if verb == "refused" and cases.change_request(rid, ("sent", "replied"), status="refused"):
        left = any(r["status"] not in cases.GIVEN_UP for r in cases.requests(cid))
        return [(f"❌ {name} noted as refused." + ("" if left else " Nobody else is being asked for this bid."),
                 [("🔍 Find others", f"c:oem:{cid}"), ("🗑 Drop", f"c:drop:{cid}")])]
    return show_case(cid, "That button is out of date")


def edit_request(rid: int, v: int, text: str) -> list:
    """The owner's reply to the Edit message. Makes a new version; Send buttons of older ones stop working."""
    change, lines = {}, text.strip().splitlines()
    while lines and (m := re.match(r"\s*(to|subject)\s*:\s*(.+)", lines[0], re.I)):
        change["email" if m.group(1).lower() == "to" else "subject"] = m.group(2).strip()
        lines.pop(0)
    if body := "\n".join(lines).strip():
        change["body"] = body
    if "email" in change:
        change.update(email=change["email"].lower(), contact_url="given by you")
        if not oem.EMAIL.fullmatch(change["email"]):
            return [f"⚠️ {html.escape(change['email'][:80])} is not an email address. Nothing was changed."]
    if len(change.get("body", "")) > MAX_BODY or len(change.get("subject", "")) > 200:
        return [f"⚠️ Too long: at most {MAX_BODY} characters of text and 200 of subject. Nothing was changed."]
    try:
        row = change and cases.change_request(rid, ("draft",), {"draft_version": v}, draft_version=v + 1, **change)
    except RuntimeError as e:
        if "23505" in str(e):
            return ["⚠️ That address already has an email for this bid. Nothing was changed."]
        raise
    return [_card(row)] if row else ["That draft has changed since or was sent already. Please use its newest message."]


def add_oem(text: str) -> list:
    m = re.match(r"/oem(?:@\w+)?\s+(\d{1,9})\s+(\S+)\s+(.+)", text.strip(), re.I | re.S)
    if not m or not oem.EMAIL.fullmatch(m.group(2)):
        return ["Send it like this: <code>/oem 3 name@company.com Company Name</code>"]
    case = cases.find("id", m.group(1))
    read = case and cases.last_read(case["id"])
    if not read or case["state"] != "needs_oem":
        return show_case(int(m.group(1)), "This case is not waiting for an OEM" if case else "")
    rows, email = cases.requests(case["id"]), m.group(2).lower()
    if sum(r["status"] not in cases.GIVEN_UP for r in rows) >= oem.MAX_OPEN:
        return [f"{oem.MAX_OPEN} companies are being asked already. Skip one first."]
    row = cases.add_request(case["id"], oem=" ".join(m.group(3).split())[:120], email=email, contact_url="given by you", **oem.draft(case, read, oem.firm()))
    old = next((r for r in rows if r["email"] == email), None)
    if not row and old:  # skipped or bounced before: the owner wants it after all
        row = cases.change_request(old["id"], ("skipped", "bounced"), status="draft", draft_version=old["draft_version"] + 1)
    return [_card(row)] if row else ["That address was asked for this bid already."]


def answer_questions(case_id: int, version: str, text: str) -> list:
    """The owner's reply to the questions about the forms."""
    case = cases.find("id", case_id)
    if not case or case["state"] not in cases.FILLING:
        return show_case(case_id, "This case takes no answers now")
    sheets = forms.sheets(case)
    if version != forms.version(sheets):
        return ["✋ The buyer's forms have changed since those questions. Please answer the newest ones."]
    asked, known = forms.questions(sheets), forms.answers(case_id)
    said, wrong = forms.parse_answers(text, asked, [q for q in asked if q["key"] not in known])
    L = [f"⚠️ {html.escape(w)}" for w in wrong]
    if said:
        cases.log(case_id, "answers", said=said)
        L.append(f"✅ {len(said)} answer(s) noted.")
        if not cases.enqueue(case_id, "forms"):
            return [("\n".join(L), [("📝 Fill the forms again", f"c:forms:{case_id}")])]
    return ["\n".join(L) or "I found no answer in that."]


def open_case(draft: dict) -> list[str]:
    case, how = cases.go_ahead(draft)
    print(f"  case {case['id']} {how}", flush=True)
    head = {"new": "🚀 Case opened", "reopened": "🚀 Case reopened", "open": "This bid already has a case"}[how]
    return show_case(case["id"], head)


def show_case(case_id: int, head: str = "") -> list[str]:
    rows = cases.tracker(case_id)
    if not rows:
        return [f"There is no case {case_id}."]
    folder = cases.find("id", case_id)["drive_folder_id"]
    return ["\n".join(([f"<b>{head}</b>"] if head else []) + case_lines(rows[0])
                      + request_lines(cases.requests(case_id))
                      + ([f'📁 <a href="{drive.link(folder)}">Files in Drive</a>'] if folder else []))]


def answer_case(text: str) -> list[str]:
    query = cases.parse_query(text)
    if not query:
        return ["Send /case with a case number, a GeM bid number, or a GeM document link."]
    case = cases.find(*query)
    if case:  # its card, at the bottom of the chat
        casecard.sync(case["id"], new=True)
        return []
    if query[0] == "gem_id":  # a bid without a card: the link itself is the go-ahead
        return open_case(cases.from_gem_link(int(query[1])))
    return [f"No case for {html.escape(query[1])}. To open one without a card, send /case with its GeM document link."]


def send_pdf(sid: str, bid: dict, reply_to) -> None:
    """Every PDF tap ends in the PDF, or in a message with the bid number and link - never in silence."""
    label = bid["key"].split(":", 1)[-1]
    url = bid.get("doc_url")

    def say(text: str) -> None:
        tg(TOKEN, "sendMessage", chat_id=CHAT, reply_to_message_id=reply_to, allow_sending_without_reply="true",
           disable_web_page_preview="true", text=text)

    try:
        pdfs = ROOT / "data" / "pdfs"
        candidates = [Path(bid["pdf"]) if bid.get("pdf") else None,  # the path may be another machine's
                      pdfs / Path(bid["pdf"]).name if bid.get("pdf") else None, pdfs / f"{sid}.pdf"]
        for p in candidates:  # an older version saved an HTML page as <sid>.pdf - never send that again
            if p and p.exists() and p.parent == pdfs and not pdftools.is_pdf_file(p):
                p.unlink()
        pdf = next((p for p in candidates if p and p.exists() and pdftools.is_pdf_file(p)), None)
        if pdf is None and bid["key"].startswith("iitism:") and not iitism.is_document(url):
            print(f"  no NIT for {label}: {url}", flush=True)
            say(f"📄 No tender document for {label} ({bid['title'][:60]}).\n"
                f"{iitism.doc_problem(url)}.\n"
                f"All that is published is the listing row: title, last date {bid.get('end') or '?'}. "
                "EMD, eligibility and specs are unknown. The bot will send the NIT if IIT ISM attaches it.\n"
                f"Tenders page: {iitism.URL}")
            return
        if pdf is None and url:
            r = requests.get(url, headers={"User-Agent": UA}, timeout=60)
            r.raise_for_status()
            try:
                pdf = pdftools.save_pdf(r.content, pdfs / f"{sid}.pdf", url, r.headers.get("Content-Type", ""))
            except pdftools.NotAPdf as e:
                print(f"  not a pdf for {label}: {e}", flush=True)
                say(f"📄 No PDF for {label} ({bid['title'][:60]}): the link opens a web page, not a document.\n"
                    f"Open it here: {url}")
                return
        if pdf is None:
            raise FileNotFoundError("no document link")
        name = "".join(c if c.isalnum() or c in "-_" else "_" for c in label) + ".pdf"
        data = pdf.read_bytes()
        last = None
        for attempt in range(3):
            try:
                tg(TOKEN, "sendDocument", chat_id=CHAT, reply_to_message_id=reply_to, allow_sending_without_reply="true",
                   caption=bid["title"][:200], files={"document": (name, data, "application/pdf")})
                print(f"  pdf sent {label}", flush=True)
                return
            except Exception as e:  # noqa: BLE001
                last = e
                time.sleep(3 * (attempt + 1))
        raise last
    except Exception as e:  # noqa: BLE001
        print(f"  pdf FAILED {label}: {e}", flush=True)
        try:
            tg(TOKEN, "sendMessage", chat_id=CHAT, reply_to_message_id=reply_to, allow_sending_without_reply="true",
               text=f"⚠️ Could not attach the PDF for {label} ({bid['title'][:60]}). Open it here: {bid.get('doc_url') or 'portal'}")
        except Exception as e2:  # noqa: BLE001
            print(f"  could not even send the fallback for {label}: {e2}", flush=True)


def on_message(m: dict) -> None:
    text = (m.get("text") or "").strip().lower()
    edit = re.search(r"\bGB-(\d+) v(\d+)\b", (m.get("reply_to_message") or {}).get("text") or "")
    if edit and text and not text.startswith("/") and cases.enabled():
        CASE_WORKERS.submit(case_task, None, lambda: edit_request(int(edit.group(1)), int(edit.group(2)), m["text"]),
                            lambda: cases.request(int(edit.group(1)))["case_id"])
        return
    reply = re.search(r"\bQA-(\d+) v(\w+)", (m.get("reply_to_message") or {}).get("text") or "")
    if reply and text and not text.startswith("/") and cases.enabled():
        CASE_WORKERS.submit(case_task, None, lambda: answer_questions(int(reply.group(1)), reply.group(2), m["text"]), int(reply.group(1)))
        return
    if text.startswith("/watching"):
        bids = [b for b in state.load()["bids"].values() if b.get("status") == "watch"]
        bids.sort(key=lambda b: b.get("end") or "9999")
        lines = [f"<b>⭐ Watching ({len(bids)})</b>"] + [
            f"• {html.escape(b['title'][:70])} – ends {b.get('end') or '?'}" for b in bids] if bids else ["Nothing on the watch list yet."]
        tg(TOKEN, "sendMessage", chat_id=CHAT, text="\n".join(lines), parse_mode="HTML")
    elif text.startswith("/tracker") and cases.enabled():
        CASE_WORKERS.submit(case_task, None, lambda: tracker_messages(cases.tracker()))
    elif text.startswith("/case") and cases.enabled():
        CASE_WORKERS.submit(case_task, None, lambda: answer_case(m["text"]))
    elif text.startswith("/oem") and cases.enabled():
        CASE_WORKERS.submit(case_task, None, lambda: add_oem(m["text"]))
    elif text.startswith(("/help", "/start")):
        tg(TOKEN, "sendMessage", chat_id=CHAT,
           text="Daily bid cards arrive each morning.\nButtons: ⭐ Watch · ⏭ Skip · 📄 PDF\n/watching – your watch list"
                + ("\n🚀 Go ahead appears on a bid once you Watch it. Each case then has one card that keeps itself up to date, "
                   "and a to-do list comes every morning.\n/tracker – open cases\n"
                   "/case – one case, by its number, GeM bid number or GeM document link\n"
                   "/oem – ask one more company for a bid" if cases.enabled() else ""))


def main() -> None:
    offset = None
    print("listening for buttons…", flush=True)
    while True:
        try:
            params = {"timeout": 50, "allowed_updates": '["message","callback_query"]'}
            if offset:
                params["offset"] = offset
            r = requests.get(f"https://api.telegram.org/bot{TOKEN}/getUpdates", params=params, timeout=65)
            r.raise_for_status()
            for u in r.json()["result"]:
                offset = u["update_id"] + 1
                q, m = u.get("callback_query"), u.get("message")
                chat = str((q or {}).get("message", {}).get("chat", {}).get("id") or (m or {}).get("chat", {}).get("id"))
                if chat != CHAT:
                    continue  # not you
                try:
                    on_button(q) if q else on_message(m)
                except Exception as e:  # noqa: BLE001 - one bad update must not stop the listener
                    print("update failed:", e, flush=True)
        except requests.RequestException as e:
            print("poll error:", e.__class__.__name__, flush=True)  # the URL holds the token
            time.sleep(10)


if __name__ == "__main__":
    main()
