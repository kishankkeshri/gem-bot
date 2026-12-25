"""One live card per case. It is edited as the case moves, so the chat holds one message per bid instead of a stream.

A one-line ping, sent as a reply to the card, only when something new needs the owner. Every morning, one to-do list.
Details (files, requirements, forms) only on a tap. The card is drawn from what Supabase holds, so drawing it twice
gives the same card, and an unchanged card is not sent again.
"""
from __future__ import annotations

import hashlib
import html
import json
import os
from datetime import datetime, timedelta, timezone

from gembot import cases, drive, forms, oem
from gembot.cards import REQUEST, tg, when_text

IST = timezone(timedelta(hours=5, minutes=30))
PHASE = {"collecting": "⏳ Collecting the bid's files", "reading": "🔎 Reading the documents", "blocked": "⛔ Blocked",
         "needs_oem": "🏭 Getting the manufacturer's letter", "preparing": "📝 Preparing the papers", "ready": "✅ Papers ready",
         "finalized": "📦 Finalized", "filed": "🏁 Filed", "dropped": "🗑 Dropped", "expired": "⌛ Closed by the buyer's deadline"}


def _send(method: str, **data) -> dict:
    return tg(os.environ["TELEGRAM_BOT_TOKEN"], method, chat_id=os.environ["TELEGRAM_CHAT_ID"], **data)


# ── what the card is made of ────────────────────────────────────────────────
def look(case_id: int) -> dict:
    """Everything the card, the to-do list and the details need, read once."""
    case = cases.find("id", case_id)
    filling = case["state"] in cases.FILLING
    sheets = forms.sheets(case) if filling else []
    said = forms.answers(case_id) if sheets else {}
    return {"case": case, "row": cases.tracker(case_id)[0], "requests": cases.requests(case_id), "files": cases.files(case_id),
            "read": cases.last_read(case_id), "sheets": sheets, "said": said, "open": [q for q in forms.questions(sheets) if q["key"] not in said],
            "search": (cases.events(case_id, "oem_search") or [{}])[-1]}


def todo(s: dict) -> list:
    """What only the owner can do now. -> [(text, button or None)]"""
    case, cid = s["case"], s["case"]["id"]
    if case["state"] in cases.CLOSED:
        return []
    out, by = [], {}
    for r in s["requests"]:
        by.setdefault(r["status"], []).append(r)
    if s["row"]["failed_job"]:
        out.append((f"tap Retry: the step “{s['row']['failed_job']}” failed", ("🔄 Retry", f"c:{s['row']['failed_job']}:{cid}")))
    if case["state"] == "blocked":
        out.append(("decide: go on anyway or drop", ("▶️ Continue anyway", f"c:go:{cid}")))
    if by.get("draft"):
        out.append((f"check and send {len(by['draft'])} email(s)", (f"✉️ Emails ({len(by['draft'])})", f"c:emails:{cid}")))
    for r in by.get("unsure", []):
        out.append((f"look in Gmail whether the email to {r['oem'][:40]} went out", ("✉️ Emails", f"c:emails:{cid}")))
    papers = [r for r in by.get("replied", []) if (r["reply"] or {}).get("papers")]
    if papers:
        out.append((f"look at the papers from {', '.join(r['oem'][:30] for r in papers)}: is it the letter?", ("📬 Answers", f"c:answers:{cid}")))
    if oem.out_of_makers(case, s["requests"], s["search"]):
        out.append(("no maker is left to ask: find others or drop", ("🔍 Find others", f"c:oem:{cid}")))
    waiting = case["state"] == "needs_oem"  # forms are filled meanwhile, but asked about only once a maker says yes (owner, 25 Dec 2026)
    if s["open"] and not waiting:
        out.append((f"answer {len(s['open'])} question(s) for the forms", ("❓ Questions", f"c:questions:{cid}")))
    made = {f["kind"] for f in s["files"]}
    if "draft" in made and not s["open"] and "signed" not in made and not waiting:
        out.append(("check the forms in Drive, then sign", ("✍️ Sign and stamp", f"c:sign-{forms.version(s['sheets'], s['said'])}:{cid}")))
    if "signed" in made and case["state"] == "ready":
        out.append(("put in your prices and file the bid on GeM", None))
    return out


def card(s: dict) -> "tuple[str, list]":
    """-> (text, rows of buttons)"""
    case, row, read, esc = s["case"], s["row"], s["read"], html.escape
    folder = f' · <a href="{drive.link(case["drive_folder_id"])}">Drive</a>' if case["drive_folder_id"] else ""
    L = [f"📁 <b>{esc(case['title'][:90])}</b>", f"<code>{esc(case['bid_ref'])}</code> · case {case['id']} · {when_text(row['days_left'])}{folder}",
         "", f"<b>{PHASE[case['state']]}</b>"]
    if read and case["state"] not in ("collecting", "reading"):
        if case["state"] == "blocked":
            L += [f"• {esc(b['reason'][:150])}" for b in case["blocker"]["items"][:3]]
        elif read.get("blockers", []):
            L.append(f"↪️ Going on despite: {esc(read['blockers'][0]['reason'][:120])}")
        else:
            L.append("🔎 No blocker found" + (f" · needs an OEM letter: {esc(read['oem'][:120])}" if read.get("oem", "") else ""))
    lost = [f for f in s["files"] if f["status"] in ("failed", "pending")]
    if lost:
        L.append(f"❌ {len(lost)} of the bid's files could not be fetched, see Details")
    if case["state"] != "collecting" and not any(f["kind"] in ("bid", "atc", "buyer_doc") for f in s["files"]):
        L.append("📭 No document has been published for this tender yet")
    for r in s["requests"]:
        L.append(f"🏭 {esc(r['oem'][:40])}: {REQUEST[r['status']]}" + (f" · {r['reminders']} follow-up(s)" if r["reminders"] else ""))
    if case["state"] == "needs_oem" and s["search"].get("no_address") and not any(r["status"] == "draft" for r in s["requests"]):
        L.append(f"🔍 No email address found for {len(s['search']['no_address'])} other compan(ies), see Details")
    kinds = [f["kind"] for f in s["files"]]
    if "draft" in kinds:
        L.append(f"📝 Forms: {kinds.count('draft')} filled in" + (f" · {kinds.count('signed')} signed" if "signed" in kinds else " · not signed")
                 + (f" · {len(s['open'])} question(s) open" if s["open"] else ""))
    if read and case["state"] in cases.FILLING:
        left = forms.left_over(read, [f["name"] for f in s["files"] if f["kind"] == "draft"])
        if left:
            L.append(f"📌 {len(left)} more paper(s) needed, see Details")
    things = todo(s)
    L += ["", "👉 <b>You:</b> " + "; ".join(t for t, _ in things) if things else
          "" if case["state"] in cases.CLOSED else "⏳ Nothing for you now"]
    buttons = [b for _, b in things if b] + ([("🔄 Retry files", f"c:collect:{case['id']}")] if lost and case["state"] not in cases.CLOSED else []) \
        + [("📄 Details", f"c:details:{case['id']}")]
    if case["state"] == "blocked" or case["state"] not in cases.CLOSED and len(buttons) < 4:
        buttons.append(("🗑 Drop", f"c:drop:{case['id']}"))
    return "\n".join(L).strip(), [buttons[i:i + 2] for i in range(0, len(buttons), 2)]


def details(s: dict) -> str:
    """Everything the card leaves out."""
    case, read, esc = s["case"], s["read"], html.escape
    icon = {"read": "✅", "partly_read": "🟠", "unsupported": "✋", "failed": "❌", "pending": "❌", "outdated": "🗂"}
    theirs = [f for f in s["files"] if f["kind"] not in ("draft", "paper", "signed", "oem_letter")]
    L = [f"📄 <b>Case {case['id']}: details</b>", "", "<b>The bid's files</b>"]
    L += [f"{icon[f['status']]} {esc(f['name'][:70])}" + (f" – {esc(f['error'])}" if f["error"] else "") for f in theirs] or ["none yet"]
    if case["bid_ref"].startswith("GEM/") and not case["gem_id"]:
        L.append("⚠️ No GeM link, so extensions can't be checked: send /case with the bid's document link")
    if read:
        L += ["", f"<i>{esc(read['summary'][:500])}</i>"] if read.get("summary") else []
        L += ["", "<b>Blockers found</b>", *(f"• {esc(b['reason'][:150])}" + (f"\n   “{esc(b['quote'][:160])}” – {esc(b['doc'][:40])}, p.{b['page']}" if b["quote"] else "")
                                             for b in read.get("blockers", [])[:5])] if read.get("blockers", []) else []
        mine = [e for e in read.get("requirements", []) if e.get("mandatory") and e.get("topic") in ("eligibility", "licence", "location")]
        if mine:
            L += ["", "<b>Only you can tell if the firm meets these</b>", *(f"• {esc(e['text'][:150])}" for e in mine[:6])]
        if read.get("submit", []):
            L += ["", f"<b>To submit ({len(read['submit'])})</b>", *(f"• {esc(e['name'][:100])}" for e in read.get("submit", [])[:12])]
        if read.get("conflicts", []):
            L += ["", "<b>The documents contradict each other</b>", *(f"• {esc(e['text'][:120])}" for e in read.get("conflicts", [])[:4])]
        unsure = [e for k in ("requirements", "submit", "facts") for e in read.get(k, []) if not e.get("ok", True)]
        if unsure:
            L += ["", f"👀 {len(unsure)} point(s) I could not confirm word for word: marked CHECK YOURSELF in the requirements file"]
        if read.get("missing", []):
            L += ["", "<b>Not read</b>", *(f"• {esc(m[:90])}" for m in read.get("missing", [])[:5])]
    for what, kind in (("Forms filled in", "draft"), ("Copies of certificates", "paper"), ("Signed and stamped", "signed"), ("From manufacturers", "oem_letter")):
        names = [f["name"] for f in s["files"] if f["kind"] == kind]
        if names:
            L += ["", f"<b>{what}</b>", *(f"• {esc(n[:90])}" for n in names)]
    money = sorted({f["title"] for sh in s["sheets"] for f in sh["plan"]["forms"] for b in sh["plan"]["fills"].values() if b["field"] == "price" and b["page"] in f["pages"]})
    if money:
        L += ["", "<b>Amounts of money left empty for you in</b>", *(f"• {esc(m[:90])}" for m in money)]
    by_hand = (forms.not_fillable(case) + (cases.events(case["id"], "forms_failed") or [{}])[-1].get("forms", [])) if case["state"] in cases.FILLING else []
    if by_hand:
        L += ["", "<b>Fill in by hand, if there is a form in it</b>", *(f"• {esc(m)}" for m in by_hand)]
    if read and case["state"] in cases.FILLING:
        left = forms.left_over(read, [f["name"] for f in s["files"] if f["kind"] == "draft"])
        L += ["", "<b>Still needed, not made by me</b>", *(f"• {esc(m[:120])}" for m in left)] if left else []
    if s["search"].get("no_address"):
        L += ["", "<b>Makers without an email address on their own site</b> (call them or use their form)",
              *(f'• <a href="{esc(c["website"])}">{esc(c["name"][:60])}</a>' for c in s["search"]["no_address"][:6] if c["website"].startswith("http")),
              f"Add one yourself: <code>/oem {case['id']} name@company.com Company Name</code>"]
    while len("\n".join(L)) > 4000:
        del L[-1]
    return "\n".join(L)


# ── keeping the card in the chat up to date ─────────────────────────────────
def message_id(case_id: int) -> "int | None":
    return (cases.events(case_id, "card") or [{}])[-1].get("message_id")


def sync(case_id: int, ping: str = "", new: bool = False) -> None:
    """Edit the card to match the case. new = post it again at the bottom. ping = news worth a notification.
    A ping is also sent when something new needs the owner."""
    s = look(case_id)
    text, rows = card(s)
    things = [t for t, _ in todo(s)]
    last = (cases.events(case_id, "card") or [{}])[-1]
    digest = hashlib.sha256(json.dumps([text, rows]).encode()).hexdigest()[:16]
    mid = None if new else last.get("message_id")
    if mid and last.get("digest") == digest and not ping:
        return
    if not mid and not new and s["case"]["state"] in cases.CLOSED:
        return  # a closed case that never had a card needs none now
    body = {"text": text, "parse_mode": "HTML", "disable_web_page_preview": "true",
            "reply_markup": json.dumps({"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in r] for r in rows]})}
    if mid:
        try:
            _send("editMessageText", message_id=mid, **body)
        except RuntimeError as e:
            if "not modified" not in str(e):
                mid = None  # deleted in the chat, or too old to edit: post it again
    if not mid:
        mid = _send("sendMessage", **body)["message_id"]
    fresh = [t for t in things if t not in last.get("todo", [])]
    note = ping or (f"👉 Needs you: {'; '.join(fresh)}" if fresh and not new else "")
    if note:
        _send("sendMessage", text=f"<b>Case {case_id}</b>: {note}", parse_mode="HTML", reply_to_message_id=mid, allow_sending_without_reply="true")
    cases.log(case_id, "card", message_id=mid, digest=digest, todo=things)


def morning() -> None:
    """The day's list: what needs the owner, case by case, with a button that brings the card down."""
    rows = cases.tracker()
    if not rows:
        return
    need, waiting = [], []
    for r in rows:
        things = todo(look(r["id"]))
        (need if things else waiting).append((r, things))
    L = [f"☀️ <b>To do today · {datetime.now(IST):%d %b}</b>"]
    for r, things in need:
        L += ["", f"<b>Case {r['id']}</b> · {html.escape(r['title'][:50])} · {when_text(r['days_left'])}", *(f"👉 {html.escape(t)}" for t, _ in things)]
    if not need:
        L.append("Nothing needs you today.")
    if waiting:
        L += ["", "⏳ Waiting, nothing for you: " + ", ".join(f"case {r['id']}" for r, _ in waiting)]
    while len("\n".join(L)) > 4000:
        del L[-2]
    buttons = [[{"text": f"Case {r['id']}: {things[0][0]}"[:60], "callback_data": f"c:show:{r['id']}"}] for r, things in need]
    _send("sendMessage", text="\n".join(L), parse_mode="HTML", disable_web_page_preview="true",
          **({"reply_markup": json.dumps({"inline_keyboard": buttons})} if buttons else {}))
