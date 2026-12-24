"""Pipeline worker: does the slow work behind the case buttons, one job at a time. Runs as gembot-worker on the Pi.

    .venv/bin/python worker.py            # forever
    .venv/bin/python worker.py --once     # the jobs due now, then exit

Every job can safely run twice. A job that fails is tried 3 times, then handed to the owner with a Retry button.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")

from gembot import casecard, cases, deep_read, drive, files, forms, gem_files, gemini, mailer, oem, pdf, state  # noqa: E402
from gembot.cards import request_card, tg  # noqa: E402
from gembot.cases import Wait  # noqa: E402
from gembot.sources import gem, iitism  # noqa: E402

IST = timezone(timedelta(hours=5, minutes=30))
POLL_SECONDS = 20
RECHECK_HOUR = 10  # after the 07:30 run
MORNING_HOUR = 9   # the day's to-do list
CARD_MINUTES = 2   # how often the case cards are brought in line with taps made in the chat
INBOX_MINUTES = 10
GRACE = timedelta(hours=3)  # GeM posts an automatic extension up to an hour after the bid closed
NEEDS_REREAD = ("collecting", "reading", "blocked", "needs_oem", "preparing", "ready")


def say(text: str, buttons: "list | None" = None, reply_to: "int | None" = None) -> None:
    extra = {"reply_markup": json.dumps({"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in buttons]]})} if buttons else {}
    if reply_to:  # under the case's card
        extra.update(reply_to_message_id=reply_to, allow_sending_without_reply="true")
    tg(os.environ["TELEGRAM_BOT_TOKEN"], "sendMessage", chat_id=os.environ["TELEGRAM_CHAT_ID"], text=text[:4090],
       parse_mode="HTML", disable_web_page_preview="true", **extra)


def title(case: dict) -> str:
    folder = f" · <a href=\"{drive.link(case['drive_folder_id'])}\">Drive</a>" if case["drive_folder_id"] else ""
    return f"<b>{html.escape(case['title'][:80])}</b>\n<code>{html.escape(case['bid_ref'])}</code> · /case_{case['id']}{folder}"


def when(iso: str) -> str:
    return datetime.fromisoformat(iso).astimezone(IST).strftime("%d %b %Y, %H:%M")


# ── collect: every file of a bid, its corrigendum and the buyer's answers ───
def wait_for_daily_run() -> None:
    """GeM must never see two streams from us. run.lock is not touched: taking it could stop the daily run."""
    if shutil.which("systemctl"):
        out = subprocess.run(["systemctl", "is-active", "gembot-daily"], capture_output=True, text=True, timeout=20).stdout.strip()
        if out in ("active", "activating", "reloading"):
            raise Wait("the daily run is using GeM", 10)


def collect(job: dict) -> None:
    """Runs after Go ahead and again every morning ('quiet': speaks only when something changed)."""
    case = cases.find("id", job["case_id"])
    if case["state"] in cases.CLOSED + ("finalized",):
        return
    cid, note = case["id"], job["payload"]
    note.setdefault("changed", False)  # kept with the job: a retry must not forget what an earlier try found
    source = gem_files.Gem(before=wait_for_daily_run)
    files.CASES.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=files.CASES) as tmpdir:
        tmp = Path(tmpdir)
        main = _main_document(case, source, tmp / "main")
        doc, found = {}, []
        if main:
            pages = pdf.page_texts(main)
            if case["gem_id"] and not pdf.mentions(pages, case["bid_ref"]):
                raise cases.NotABid(f"GeM's document {case['gem_id']} is not {case['bid_ref']}")
            doc, found = cases.from_pages(pages), gem_files.links(main, pages)
            note["changed"] |= files.keep(cid, "bid", "Bid document", main, case["doc_url"])
        corrigendum = ""
        if case["gem_id"]:
            corrigendum, extra = source.corrigendum(case["gem_id"])
            found += extra
            answers = source.answers(case["gem_id"])
            if corrigendum:
                note["changed"] |= _keep_text(cid, "corrigendum", "Corrigendum", corrigendum, tmp) and not gem_files.only_dates(corrigendum)
            if answers:
                note["changed"] |= _keep_text(cid, "qa", "Buyer's answers", answers, tmp)

        # The deadline first: a closed bid needs no more downloads
        end = gem_files.end_from(corrigendum) or doc.get("end_at") or case["end_at"]
        moved = end and (not case["end_at"] or datetime.fromisoformat(end) != datetime.fromisoformat(case["end_at"]))
        if moved:
            cases.update(cid, end_at=end)
            cases.log(cid, "end_date", was=case["end_at"], now=end)
        if end and datetime.fromisoformat(end) + GRACE < datetime.now(timezone.utc):
            if cases.move(cid, (case["state"],), "expired"):
                casecard.sync(cid, f"⌛ the bid closed on <b>{when(end)}</b>" + (", extensions included" if case["gem_id"] else "") + ". The case is closed.")
            return

        current, linked = cases.files(cid), {url for _, _, url in found}
        have = {f["source_url"] for f in current if f["sha256"] and f["source_url"]}
        for f in current:  # a file the buyer took out of the bid no longer counts
            if main and f["source_url"] and f["kind"] != "bid" and f["source_url"] not in linked:
                cases.set_file_status(f["id"], "outdated")
                note["changed"] = True
        dropped = 0
        for i, (kind, name, url) in enumerate(found):
            if url in have:
                continue
            if not gem_files.allowed(url):
                cases.record_file(cid, kind, name, source_url=url, status="unsupported", error="on another website – open it yourself")
                continue
            try:
                note["changed"] |= files.keep(cid, kind, name, source.download(url, tmp / f"f{i}" / "file"), url)
            except requests.RequestException as e:
                gone = isinstance(e, requests.HTTPError) and e.response is not None and e.response.status_code < 500
                dropped += not gone
                cases.record_file(cid, kind, name, source_url=url, status="failed",
                                  error="nothing found at that link" if gone else "the website dropped the connection")
            except gem_files.TooBig as e:
                cases.record_file(cid, kind, name, source_url=url, status="unsupported", error=f"{e} – open it yourself")
    if dropped and job["attempts"] < cases.MAX_ATTEMPTS:
        raise ConnectionError(f"{dropped} file(s) dropped")

    changed = note["changed"]
    if drive.enabled():
        cases.enqueue(cid, "drive")  # before the read, so its report can link the folder
    reread = case["state"] == "collecting" or changed
    if reread and cases.move(cid, NEEDS_REREAD, "reading"):
        cases.enqueue(cid, "read")
    news = [f"📅 the end date is now <b>{when(end)}</b>" if moved and case["end_at"] else "",
            "🔁 the bid's documents changed, so I am reading them again" if changed and case["state"] != "collecting" else ""]
    if any(news):
        casecard.sync(cid, " · ".join(filter(None, news)))


def _main_document(case: dict, source: gem_files.Gem, dest: Path) -> "Path | None":
    if case["gem_id"]:
        return _pdf_only(source.download(f"{gem.BASE}/showbidDocument/{case['gem_id']}", dest))
    card = state.load()["bids"].get(case["card_sid"] or "", {})
    saved = ROOT / "data" / "pdfs" / Path(card["pdf"]).name if card.get("pdf") else None
    if saved and pdf.is_pdf_file(saved):
        dest.write_bytes(saved.read_bytes())
        return dest
    return _pdf_only(source.download(case["doc_url"], dest)) if iitism.is_document(case["doc_url"]) and gem_files.allowed(case["doc_url"]) else None


def _pdf_only(path: Path) -> Path:
    if not pdf.is_pdf_file(path):
        raise pdf.NotAPdf("the bid link did not return a PDF")
    return path


def _keep_text(cid: int, kind: str, name: str, text: str, tmp: Path) -> bool:
    f = tmp / f"{kind}.txt"
    f.write_text(text)
    return files.keep(cid, kind, name, f)


# ── read: what the bid demands, and whether we can go on ────────────────────
def read(job: dict) -> None:
    case = cases.find("id", job["case_id"])
    if case["state"] != "reading":
        return
    r = deep_read.read(case, deep_read.model())
    cases.log(case["id"], "read", **r)
    reasons = [b["reason"] for b in r["blockers"]]
    accepted = case["override_at"] and set(reasons) <= {b["reason"] for b in (case["blocker"] or {}).get("items", [])}
    blocked = bool(reasons) and not accepted  # Continue anyway holds until a new blocker turns up
    asked = cases.requests(case["id"])
    if any(q["status"] == "received" for q in asked):
        r["next"] = "preparing"  # the letter is here
    to = "blocked" if blocked else r["next"]
    if cases.move(case["id"], ("reading",), to, **({"blocker": {"items": r["blockers"], "next": r["next"]}, "override_at": None} if blocked else {})):
        if to == "needs_oem" and not asked:
            cases.enqueue(case["id"], "oem")
        if to != "blocked":
            cases.enqueue(case["id"], "forms")


# ── drive: the bid's files where the owner can open them ────────────────────
def to_drive(job: dict) -> None:
    case = cases.find("id", job["case_id"])
    if case["state"] not in cases.CLOSED:
        drive.sync(case)


# ── oem: who can give the letter, the emails, and their answers ─────────────
def show_request(case: dict, row: dict) -> None:
    text, buttons = request_card(row, oem.subject(row), "" if mailer.live() else mailer.us() or "your own address", row["email"].split("@")[1] in oem.FREE)
    say(text, buttons)


def find_oems(job: dict) -> None:
    case = cases.find("id", job["case_id"])
    read_ = cases.last_read(case["id"])
    if case["state"] != "needs_oem" or not read_:
        return
    rows = cases.requests(case["id"])
    room = min(oem.MAX_OPEN - sum(r["status"] not in cases.GIVEN_UP for r in rows), oem.MAX_ASKED - len(rows))
    if room <= 0:
        return
    made, no_address = 0, []
    for c in oem.find(case, read_, [r["oem"] for r in rows]):
        if made == room:
            break
        found = oem.address(c)
        row = found and cases.add_request(case["id"], oem=c["name"][:120], email=found[0], contact_url=found[1],
                                          **oem.draft(case, read_, oem.firm()))
        if row:
            made += 1
            if mailer.enabled() and os.environ.get("OEM_AUTO_SEND", "1") != "0":  # owner's choice of 22 Dec 2026: no Send tap
                mailer.queue(row, "auto")
        elif not found:
            no_address.append({k: c[k][:200] for k in ("name", "website", "why")})
    cases.log(case["id"], "oem_search", made=made, no_address=no_address)  # the card says what came of it
    if not made:
        casecard.sync(case["id"], "🔍 No maker with an email address found" + (f" ({len(no_address)} without one, see Details)" if no_address else ""))


def mail(job: dict) -> None:
    """mailer.queue or a follow-up makes this job. n = 0 for the request, 1 or 2 for a reminder."""
    rid, n = job["payload"]["request"], job["payload"]["n"]
    row, case = cases.request(rid), cases.find("id", job["case_id"])
    name = html.escape(row["oem"][:80])
    if case["state"] in cases.CLOSED:
        cases.change_request(rid, ("sending",), status="skipped")
        say(f"⏭ {title(case)}\nThe email to {name} was not sent: the case is closed.")
        return
    try:
        to = mailer.send(rid, n, again=job["attempts"] > 1)
    except mailer.Refused as e:
        if n == 0 and (row := cases.change_request(rid, ("sending",), status="draft", draft_version=row["draft_version"] + 1)):
            say(f"❌ {title(case)}\nThe email to {name} did not go out: {html.escape(str(e))}. Check the address and send again.")
            show_request(case, row)
        elif n:
            say(f"❌ {title(case)}\nThe reminder to {name} did not go out: {html.escape(str(e))}.")
        if n == 0:
            emailed(case)
        return
    except mailer.Unsure:
        if n == 0:
            cases.change_request(rid, ("sending",), status="unsure")
        say(f"❓ {title(case)}\nThe line broke while sending to {name}, and the email is not in Gmail's Sent folder. Please look in Gmail. "
            "I will not send it again by myself.",
            [("It was sent", f"o:sent:{rid}:{row['draft_version']}"), ("Make it a draft again", f"o:again:{rid}:{row['draft_version']}")] if n == 0 else None)
        if n == 0:
            emailed(case)
        return
    if n == 0 and not cases.change_request(rid, ("sending",), status="sent", sent_at=cases.now()):
        return
    sent(case, row, to, n)
    if n == 0:
        emailed(case)


def emailed(case: dict) -> None:
    """Once the last email on its way is out: one line naming everyone written to."""
    rows = cases.requests(case["id"])
    if any(r["status"] == "sending" for r in rows):
        return
    out = [r for r in rows if r["status"] not in ("draft", "sending", "skipped", "unsure")]
    if out:
        casecard.sync(case["id"], f"✉️ <b>Emailed {len(out)} maker(s):</b> " + ", ".join(html.escape(r["oem"][:40]) for r in out))


def sent(case: dict, row: dict, to: str, n: int = 0) -> None:
    cases.log(case["id"], "sent", request=row["id"], reminder=n, test=row["test_mode"])
    oem.remind_later(row, n + 1)  # the card shows it went; only an answer is news


def remind(job: dict) -> None:
    """A short follow-up, sent without a tap (Kishan's choice of 22 Dec 2026), only while no answer has come."""
    row, case, n = cases.request(job["payload"]["request"]), cases.find("id", job["case_id"]), job["payload"]["n"]
    if row["status"] != "sent" or row["reminders"] != n - 1 or case["state"] != "needs_oem":
        return
    if wait := oem.minutes_to_working_day():
        raise Wait("Sunday", wait)
    if cases.change_request(row["id"], ("sent",), {"reminders": n - 1}, reminders=n, last_reminder_at=cases.now()):
        cases.log(case["id"], "auto", what="remind", request=row["id"], n=n)
        cases.enqueue(case["id"], "mail", f"{row['id']}-{n}", request=row["id"], n=n)


def check_inbox() -> None:
    rows = cases.awaiting_mail() if mailer.enabled() else []
    if not rows:
        return
    for row, kind, mid, message in mailer.answers(rows, cases.seen_mail({r["case_id"] for r in rows})):
        case = cases.find("id", row["case_id"])
        try:
            _answer(case, row, kind, message)
        except Exception as e:  # noqa: BLE001 - one odd email must not hide the next
            print(f"mail case {case['id']}: {e.__class__.__name__}", flush=True)
            say(f"📬 {title(case)}\nThere is an email about <b>{html.escape(row['oem'][:80])}</b> that I could not handle. Please open it in Gmail.")
        cases.log(case["id"], "mail", id=mid, request=row["id"], what=kind)


def _answer(case: dict, row: dict, kind: str, message) -> None:
    who, esc, under = f"<b>{html.escape(row['oem'][:80])}</b>", html.escape, casecard.message_id(case["id"])
    if kind == "bounce":
        cases.change_request(row["id"], ("sent",), status="bounced")
        _ask_others_if_none_left(case)
        say(f"↩️ {title(case)}\nThe email to {who} ({esc(row['email'])}) could not be delivered. If you find a better address:\n"
            f"<code>/oem {case['id']} name@company.com {esc(row['oem'][:60])}</code>", reply_to=under)
        return
    text = mailer.text_of(message)
    if kind == "auto":
        say(f"🤖 {title(case)}\nAutomatic answer from {who}, so I keep waiting:\n\n{esc(text[:500])}", reply_to=under)
        return
    if kind == "maybe":
        say(f"📨 {title(case)}\nThis email came from {who}, but it is not an answer to ours. Open it in Gmail if it matters:\n"
            f"<i>{esc(str(message.get('Subject') or 'no subject')[:150])}</i>", reply_to=under)
        return
    reply, papers = {"from": str(message.get("From"))[:200], "text": text[:5000]}, mailer.attachments(message)
    if not papers and oem.declined(text) and cases.change_request(row["id"], ("sent", "replied"), status="refused", replied_at=cases.now(), reply=reply):
        casecard.sync(case["id"], f"❌ {who} declined: “{esc(text[:150])}”")
        _ask_others_if_none_left(case)
        return
    cases.change_request(row["id"], ("sent", "replied"), status="replied", replied_at=cases.now(), reply=reply)
    L = [f"📬 {title(case)}", f"Answer from {who}:", "", (esc(text[:400]) or "<i>(no text, only what is attached)</i>") + ("…" if len(text) > 400 else "")]
    for name, data in papers:
        L.append(_keep_attachment(case, row, name, data))
    if drive.enabled():
        cases.enqueue(case["id"], "drive")
    L.append(_answer_back(case, row, message, bool(papers)))
    say("\n".join(L), [("✅ Letter received", f"o:received:{row['id']}:0"), ("❌ They refused", f"o:refused:{row['id']}:0")], reply_to=under)


def _answer_back(case: dict, row: dict, message, papers: bool) -> str:
    """Write back by ourselves (owner's choice of 24 Dec 2026): thanks, our details, whom to call. -> a line for the message"""
    if sum(e.get("request") == row["id"] for e in cases.events(case["id"], "answered")) >= oem.MAX_ANSWERS:
        return "✋ Not answered by me: we have written back to them often enough, please reply yourself"
    try:
        address = forms.details().get("address", "")
    except Exception:  # noqa: BLE001 - the firm's papers are not on this machine
        address = ""
    try:
        to = mailer.answer(row, message, oem.answer(row, oem.firm(), mailer.us(), address, papers))
    except (mailer.Refused, mailer.Unsure, Wait) as e:
        return f"⚠️ I could not write back ({html.escape(str(e) or e.__class__.__name__)[:80]}), please reply yourself"
    cases.log(case["id"], "answered", request=row["id"], to=to)
    return "↩️ I wrote back with our details and the contact number"


def _ask_others_if_none_left(case: dict) -> None:
    """Every maker said no or could not be reached: look for others, up to oem.MAX_ASKED in all."""
    rows = cases.requests(case["id"])
    if case["state"] == "needs_oem" and all(r["status"] in cases.GIVEN_UP for r in rows) and len(rows) < oem.MAX_ASKED:
        cases.enqueue(case["id"], "oem")


def _keep_attachment(case: dict, row: dict, name: str, data: bytes) -> str:
    """Save it and say whether it names this bid and our firm. -> a line for the message"""
    files.CASES.mkdir(parents=True, exist_ok=True)
    full = f"{row['oem'][:40]}: {name}"
    with tempfile.TemporaryDirectory(dir=files.CASES) as tmp:
        f = Path(tmp) / "file"
        f.write_bytes(data)
        files.keep(case["id"], "oem_letter", full, f)
    saved = [x for x in cases.files(case["id"]) if x["kind"] == "oem_letter" and x["name"].startswith(full)]
    words = deep_read._letters(" ".join(p for x in saved for p in files.load(case["id"], x)["pages"]))
    part = " (some pages could not be read)" if any(x["status"] == "partly_read" for x in saved) else ""
    if not words:
        return f"📎 {html.escape(name)} – I can't read it, please check it yourself"
    lacks = [what for what, needle in (("the bid number", case["bid_ref"].split(":", 1)[-1]), ("our firm's name", oem.firm()["name"]))
             if deep_read._letters(needle) not in words]
    return f"📎 {html.escape(name)} – " + (f"⚠️ does not name {' or '.join(lacks)}" if lacks else "names this bid and our firm") + part


# ── forms: the buyer's annexures, filled in and - after a tap - signed ───────
def fill_forms(job: dict) -> None:
    """'sign' in the job = the owner tapped Apply signature on exactly this version of the forms."""
    case = cases.find("id", job["case_id"])
    read_ = cases.last_read(case["id"])
    if case["state"] not in cases.FILLING or not read_:
        return
    cid, esc, sign = case["id"], html.escape, job["payload"].get("sign")
    sheets = forms.sheets(case, ask=True)
    said, asked = forms.answers(cid), forms.questions(sheets)
    open_ = [q for q in asked if q["key"] not in said]
    version = forms.version(sheets, said)
    if sign and (open_ or sign != version):
        say(f"✋ {title(case)}\nNothing was signed: the forms have changed since that message. Please look at them again.")
        sign = None

    made, failed = forms.make(case, sheets, said, signed=bool(sign))
    if sign:
        files.save(cid, "signed", made)
        cases.log(cid, "signed", version=version, names=list(made))
    else:
        papers = forms.papers(case, read_)
        files.save(cid, "paper", papers)
        if files.save(cid, "draft", made):
            files.save(cid, "signed", {})  # a signature counts only for what was signed
        if not open_:
            cases.move(cid, ("preparing",), "ready")
    if drive.enabled():
        cases.enqueue(cid, "drive")
    if sign:
        casecard.sync(cid, f"✍️ <b>{len(made)} form(s) signed and stamped</b>, dated {forms.today():%d/%m/%Y}. They are in the folder "
                           f"“{drive.PARTS['final']}” in a minute. Check them before you upload anything.")
    elif failed:
        cases.log(cid, "forms_failed", forms=failed)  # Details lists them


HANDLERS = {"collect": collect, "drive": to_drive, "read": read, "oem": find_oems, "mail": mail, "remind": remind, "forms": fill_forms}


# ── the loop ────────────────────────────────────────────────────────────────
def run(job: dict) -> None:
    """One job, start to finish. Whatever happens, the job leaves the 'running' state and the owner is not left waiting."""
    label = f"{job['kind']} case {job['case_id']}"
    try:
        if job["attempts"] > cases.MAX_ATTEMPTS:
            raise RuntimeError("the worker was cut off every time")
        HANDLERS[job["kind"]](job)
        cases.finish(job)
        print(f"done {label}", flush=True)
    except Wait as e:
        print(f"wait {label}: {e}", flush=True)
        cases.postpone(job, e.minutes, str(e), counts=False, **({"told": e.tell} if e.tell else {}))
        if e.tell and job["payload"].get("told") != e.tell:
            say(e.tell)
    except gem_files.BotCheck:
        tell = ("🛑 GeM is asking for a browser check, so I have stopped asking it for files. Please open "
                "bidplus.gem.gov.in in your browser once. I will try again in 3 hours.")
        print(f"bot check {label}", flush=True)
        cases.postpone(job, 180, "GeM bot check", counts=False, told=tell)
        if job["payload"].get("told") != tell:
            say(tell)
    except Exception as e:  # noqa: BLE001
        why = f"{e.__class__.__name__}: {str(e)[:120]}"
        print(f"failed {label} (attempt {job['attempts']}): {e.__class__.__name__}", flush=True)
        final = job["attempts"] >= cases.MAX_ATTEMPTS or isinstance(e, cases.NotABid)
        if not final:
            cases.postpone(job, 10 * job["attempts"], why, counts=True)
            return
        cases.finish(job, "failed", why)
        case = cases.find("id", job["case_id"])
        reason = str(e) if isinstance(e, (cases.NotABid, gemini.BadAnswer)) else "GeM did not answer" if isinstance(e, requests.RequestException) else why
        say(f"❌ {title(case)}\nThis step failed: {html.escape(reason[:200])}", [("🔄 Retry", f"c:{job['kind']}:{case['id']}")], casecard.message_id(case["id"]))
    finally:
        _card(job["case_id"])


def _card(case_id: "int | None") -> None:
    """Bring the case's card in line. A card that can't be updated now is put right on the next round."""
    if case_id:
        try:
            casecard.sync(case_id)
        except Exception as e:  # noqa: BLE001
            print(f"card {case_id}: {e.__class__.__name__}: {str(e)[:80]}", flush=True)


def daily_messages(state: dict) -> None:
    """The cards every few minutes (taps change cases too), the to-do list once each morning."""
    now = datetime.now(IST)
    if time.time() >= state.get("cards_at", 0):
        state["cards_at"] = time.time() + CARD_MINUTES * 60
        for row in cases.tracker():
            _card(row["id"])
    mark = files.CASES / "last_morning.txt"
    if now.hour >= MORNING_HOUR and not (mark.exists() and mark.read_text() == now.date().isoformat()):
        files.CASES.mkdir(parents=True, exist_ok=True)
        mark.write_text(now.date().isoformat())  # first: a failed list is not sent twice
        casecard.morning()


def recheck_open_cases() -> None:
    """Once a day: look for extensions, changed terms and deadlines that passed."""
    now, mark = datetime.now(IST), files.CASES / "last_recheck.txt"
    if now.hour < RECHECK_HOUR or (mark.exists() and mark.read_text() == now.date().isoformat()):
        return
    for case in cases.open_cases():
        if case["state"] != "collecting":
            cases.enqueue(case["id"], "collect", quiet=True)
    files.CASES.mkdir(parents=True, exist_ok=True)
    mark.write_text(now.date().isoformat())


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    once = ap.parse_args().once
    if not cases.enabled():
        sys.exit("PIPELINE is off")
    import fcntl
    files.CASES.mkdir(parents=True, exist_ok=True)
    lock = open(files.CASES / "worker.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("another worker is already running")
    for left in files.CASES.glob("tmp*"):  # of a job that was cut off; only we make them, and we hold the lock
        shutil.rmtree(left, ignore_errors=True)
    started, inbox_at, told = False, 0.0, ""
    messages: dict = {}
    while True:
        job = None
        try:
            if not started:
                cases.release_jobs()
                started = True
                print("worker ready", flush=True)
            recheck_open_cases()
            daily_messages(messages)
            if time.time() >= inbox_at:
                inbox_at = time.time() + INBOX_MINUTES * 60
                try:
                    check_inbox()
                    told = ""
                except Wait as e:
                    print(f"inbox: {e}", flush=True)
                    if e.tell and e.tell != told:
                        told = e.tell
                        say(told)
            job = cases.claim(HANDLERS)
            if job:
                run(job)
        except Exception as e:  # noqa: BLE001 - Supabase or Telegram away: the job's lease brings it back
            print(f"loop: {e.__class__.__name__}: {str(e)[:60]}", flush=True)
            time.sleep(60 if not once else 0)
        if not job:
            if once:
                return
            time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
