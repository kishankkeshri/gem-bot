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

from gembot import cases, deep_read, drive, files, gem_files, gemini, pdf, state  # noqa: E402
from gembot.cards import tg  # noqa: E402
from gembot.cases import Wait  # noqa: E402
from gembot.sources import gem, iitism  # noqa: E402

IST = timezone(timedelta(hours=5, minutes=30))
POLL_SECONDS = 20
RECHECK_HOUR = 10  # after the 07:30 run
GRACE = timedelta(hours=3)  # GeM posts an automatic extension up to an hour after the bid closed
NEEDS_REREAD = ("collecting", "reading", "blocked", "needs_oem", "preparing", "ready")


def say(text: str, buttons: "list | None" = None) -> None:
    extra = {"reply_markup": json.dumps({"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in buttons]]})} if buttons else {}
    tg(os.environ["TELEGRAM_BOT_TOKEN"], "sendMessage", chat_id=os.environ["TELEGRAM_CHAT_ID"], text=text[:4090],
       parse_mode="HTML", disable_web_page_preview="true", **extra)


def send_file(name: str, text: str, caption: str) -> None:
    tg(os.environ["TELEGRAM_BOT_TOKEN"], "sendDocument", chat_id=os.environ["TELEGRAM_CHAT_ID"], caption=caption[:1000],
       files={"document": (name, text.encode(), "text/plain")})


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
                say(f"⌛ {title(case)}\nThis bid closed on <b>{when(end)}</b>"
                    + (", extensions included." if case["gem_id"] else ".") + " The case is closed.")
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
    if not note.get("quiet") or changed or moved:
        _report_files(case, end if moved and case["end_at"] else None, changed and case["state"] != "collecting")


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


def _report_files(case: dict, new_end: "str | None", changed: bool) -> None:
    rows = cases.files(case["id"])
    icon = {"read": "✅", "partly_read": "🟠", "unsupported": "✋", "failed": "❌", "pending": "❌"}
    L = [f"📂 {title(case)}"]
    if new_end:
        L.append(f"📅 <b>End date is now {when(new_end)}</b>")
    if changed:
        L.append("🔁 <b>The bid's documents changed</b> – reading them again")
    for f in rows:
        note = f["error"] or ("some pages are unreadable scans" if f["status"] == "partly_read" else "")
        name = html.escape(f["name"][:70])
        if note and f["source_url"]:
            name = f'<a href="{html.escape(f["source_url"])}">{name}</a>'
        L.append(f"{icon[f['status']]} {name}" + (f" – {html.escape(note)}" if note else ""))
    if not rows:
        L.append("No document has been published for this tender yet.")
    if case["bid_ref"].startswith("GEM/") and not case["gem_id"]:
        L.append("⚠️ I don't have GeM's link for this bid, so extensions can't be checked. Open it on GeM and send me "
                 "/case with the document link.")
    while len("\n".join(L)) > 4000:
        L[-1:] = []
    say("\n".join(L), [("🔄 Retry missing files", f"c:collect:{case['id']}")] if any(f["status"] == "failed" for f in rows) else None)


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
    to = "blocked" if blocked else r["next"]
    if cases.move(case["id"], ("reading",), to, **({"blocker": {"items": r["blockers"], "next": r["next"]}, "override_at": None} if blocked else {})):
        _report_read(case, r, blocked)


def _report_read(case: dict, r: dict, blocked: bool) -> None:
    esc = html.escape

    def names(entries: list, key: str, limit: int) -> list:
        return [f"• {esc(e[key][:120])}" for e in entries[:limit]] + ([f"…and {len(entries) - limit} more in the file"] if len(entries) > limit else [])

    L = [f"🔎 {title(case)}", f"<i>{esc(r['summary'][:400])}</i>", ""]
    if blocked:
        L.append("⛔ <b>Blocked as things stand</b>")
        for b in r["blockers"][:5]:
            L.append(f"• {esc(b['reason'][:200])}")
            if b["quote"]:
                L.append(f"   “{esc(b['quote'][:160])}” – {esc(b['doc'][:40])}, p.{b['page']}")
    elif r["next"] == "needs_oem":
        L.append(f"🏭 <b>Needs an OEM letter</b>: {esc(r['oem'][:250])}")
    else:
        L.append("✅ <b>No blocker found</b> – documents can be prepared")
    if r["blockers"] and not blocked:
        L.append("↪️ Going on although blocked, as you decided")
    firm = [e for e in r["requirements"] if e["mandatory"] and e["topic"] in ("eligibility", "licence", "location")]
    if firm:
        L += ["", "🧾 <b>Only you can tell if the firm meets these</b>", *names(firm, "text", 6)]
    if r["submit"]:
        L += ["", f"📎 <b>To submit ({len(r['submit'])})</b>", *names(r["submit"], "name", 12)]
    if r["conflicts"]:
        L += ["", "⚠️ <b>The documents contradict each other</b>", *names(r["conflicts"], "text", 4)]
    unsure = [e for k in ("requirements", "submit", "facts") for e in r[k] if not e["ok"]]
    if unsure:
        L += ["", f"👀 {len(unsure)} point(s) I could not confirm word for word – marked CHECK YOURSELF in the file"]
    if r["missing"]:
        L += ["", "❌ <b>Not read, so this may be incomplete</b>", *(f"• {esc(m[:90])}" for m in r["missing"][:5])]
    while len("\n".join(L)) > 4000:
        del L[-1]
    buttons = [("▶️ Continue anyway", f"c:go:{case['id']}"), ("🗑 Drop", f"c:drop:{case['id']}")] if blocked else [("🗑 Drop", f"c:drop:{case['id']}")]
    say("\n".join(L), buttons)
    send_file(f"{case['bid_ref'].replace('/', '_').replace(':', '_')}_requirements.txt", deep_read.as_text(case, r),
              "Every requirement with its quote and page")


# ── drive: the bid's files where the owner can open them ────────────────────
def to_drive(job: dict) -> None:
    case = cases.find("id", job["case_id"])
    if case["state"] not in cases.CLOSED:
        drive.sync(case)


HANDLERS = {"collect": collect, "drive": to_drive, "read": read}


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
        say(f"❌ {title(case)}\nThis step failed: {html.escape(reason[:200])}", [("🔄 Retry", f"c:{job['kind']}:{case['id']}")])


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
    started = False
    while True:
        job = None
        try:
            if not started:
                cases.release_jobs()
                started = True
                print("worker ready", flush=True)
            recheck_open_cases()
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
