"""Pipeline cases: one per bid you tapped Go ahead on. The only module that writes the pipeline tables.

Supabase is the working store here (unlike the daily run), so a failure is raised, never swallowed.
Every change is safe to repeat: a double tap finds the case already open and the job already queued.
"""
from __future__ import annotations

import os
import re
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from gembot import parse_static, pdf, state, store
from gembot.http import PoliteSession
from gembot.sources import gem

ROOT = Path(__file__).resolve().parents[1]
CLOSED = ("filed", "dropped", "expired")
FILLING = ("needs_oem", "preparing", "ready")  # states in which the buyer's forms are filled
REOPENABLE = ("dropped", "expired")
GEM_BID = r"GEM/\d{4}/B/\d+"
MAX_ATTEMPTS = 3
LEASE_MINUTES = 60  # longer than any one job takes


class NotABid(Exception):
    """The link or card does not lead to one clear bid. The message is shown in the chat."""


class Wait(Exception):
    """A job can't go on now, but nothing failed: try again later. `tell` = the owner should hear about it, once."""

    def __init__(self, why: str, minutes: float, tell: str = ""):
        super().__init__(why)
        self.minutes, self.tell = minutes, tell


def enabled() -> bool:
    """PIPELINE=off (default) | test | live."""
    return os.environ.get("PIPELINE", "off").lower() in ("test", "live") and store.enabled()


# ── what a case is made from ────────────────────────────────────────────────
def from_pages(pages: list) -> dict:
    """Case fields a bid document states. The GeM number is the document's own, not one it merely mentions."""
    facts = parse_static.parse(pages) if pages else {}
    val = {k: v["value"] for k, v in facts.items() if isinstance(v, dict) and v.get("value")}
    own = set(re.findall(rf"Bid Number\s*:?\s*({GEM_BID})", " ".join(pages)))
    return {"bid_ref": own.pop() if len(own) == 1 else None, "title": val.get("item"), "org": val.get("org"),
            "end_at": store._ts(val.get("end_date"))}


def from_card(sid: str, cards: dict, data: Path = ROOT / "data") -> dict:
    """An IIT tender that runs on GeM gets its GeM number, so both listings lead to one case."""
    card = cards[sid]
    key, url = card["key"], card.get("doc_url") or ""
    source, _, external = key.partition(":")
    stem = Path(card["pdf"]).stem if card.get("pdf") else ""
    text = data / "text" / f"{stem}.txt"
    doc = from_pages(text.read_text().split("\n\f\n") if stem and text.exists() else [])
    twin = cards.get(state.short_id(f"gem:{doc['bid_ref']}"), {})  # the same bid's card from the GeM listing
    ids = re.findall(r"/showbidDocument/(\d+)", f"{url} {twin.get('doc_url')}")
    if not ids and stem and doc["bid_ref"]:
        ids = sorted(set(re.findall(r"/bid-(\d+)/", " ".join(pdf.links(data / "pdfs" / f"{stem}.pdf")))))
    return {"bid_ref": external if source == "gem" else (doc["bid_ref"] or key),
            "gem_id": int(ids[0]) if len(ids) == 1 else None,
            "card_sid": sid, "card_key": key, "title": card.get("title") or doc["title"] or external,
            "org": card.get("org") or doc["org"], "doc_url": url or None,
            "end_at": doc["end_at"] or (f"{card['end']}T23:59:59+05:30" if card.get("end") else None)}


def from_gem_link(gem_id: int) -> dict:
    """A bid that never had a card: read its public document once to learn its number, title and end date."""
    url = f"{gem.BASE}/showbidDocument/{gem_id}"
    r = PoliteSession(os.environ.get("HTTP_USER_AGENT", "GemBot/0.1")).get(url, retries=4)
    with tempfile.TemporaryDirectory() as tmp:
        try:
            doc = from_pages(pdf.page_texts(pdf.save_pdf(r.content, Path(tmp) / "bid.pdf", url)))
        except pdf.NotAPdf:
            raise NotABid("GeM did not return a bid document for that link. Open it in a browser to check.") from None
    if not doc["bid_ref"]:
        raise NotABid("That document has no GeM bid number (it may be a reverse auction).")
    return dict(doc, title=doc["title"] or doc["bid_ref"], gem_id=gem_id, doc_url=url)


# ── reading ─────────────────────────────────────────────────────────────────
def parse_query(text: str) -> "tuple[str, str] | None":
    """'/case 3', '/case_3', a GeM bid number or a GeM document link -> (column, value)."""
    arg = re.sub(r"^/case(@\w+)?[\s_]*", "", text.strip(), flags=re.I)
    if m := re.search(r"showbidDocument/(\d{1,18})\b", arg, re.I):
        return "gem_id", m.group(1)
    if m := re.search(GEM_BID, arg, re.I):
        return "bid_ref", m.group(0).upper()
    return ("id", arg) if re.fullmatch(r"\d{1,9}", arg) else None


def find(column: str, value) -> "dict | None":
    rows = store._req("GET", "bid_cases", params={column: f"eq.{value}", "select": "*", "limit": "1"})
    return rows[0] if rows else None


def tracker(case_id: "int | None" = None) -> list:
    params = {"select": "*", "order": "end_at.asc.nullslast,id.asc"}
    params.update({"id": f"eq.{case_id}"} if case_id else {"state": f"not.in.({','.join(CLOSED)})"})
    return store._req("GET", "bid_tracker", params=params)


def open_cases() -> list:
    return store._req("GET", "bid_cases", params={"state": f"not.in.({','.join(CLOSED + ('finalized',))})", "select": "*", "order": "id"})


def last_read(case_id: int) -> "dict | None":
    rows = store._req("GET", "bid_case_events", params={"case_id": f"eq.{case_id}", "kind": "eq.read", "select": "detail", "order": "id.desc", "limit": "1"})
    return rows[0]["detail"] if rows else None


def events(case_id: int, kind: str) -> list:
    """The details of every event of one kind, oldest first."""
    rows = store._req("GET", "bid_case_events", params={"case_id": f"eq.{case_id}", "kind": f"eq.{kind}", "select": "detail", "order": "id"})
    return [r["detail"] for r in rows]


def files(case_id: int) -> list:
    """The current version of every file of a case."""
    return store._req("GET", "bid_files", params={"case_id": f"eq.{case_id}", "status": "neq.outdated", "select": "*", "order": "id"})


# ── changing ────────────────────────────────────────────────────────────────
def log(case_id: int, kind: str, **detail) -> None:
    store._req("POST", "bid_case_events", body={"case_id": case_id, "kind": kind, "detail": detail}, prefer="return=minimal")


def update(case_id: int, **fields) -> None:
    store._req("PATCH", "bid_cases", params={"id": f"eq.{case_id}"}, body=fields, prefer="return=minimal")


def move(case_id: int, came_from: tuple, to: str, **fields) -> bool:
    """Change state only if the case is still where the caller thinks it is. False = it has moved on."""
    if not store._req("PATCH", "bid_cases", params={"id": f"eq.{case_id}", "state": f"in.({','.join(came_from)})"},
                      body=dict(fields, state=to), prefer="return=representation"):
        return False
    log(case_id, "state", to=to)
    return True


def enqueue(case_id: "int | None", kind: str, key: str = "", after_minutes: float = 0, **payload) -> bool:
    """False = the same job is already waiting or running."""
    later = {"run_after": _at(after_minutes)} if after_minutes else {}
    try:
        store._req("POST", "pipeline_jobs", prefer="return=minimal",
                   body=dict(later, case_id=case_id, kind=kind, key=key, payload=payload))
        return True
    except RuntimeError as e:
        if "23505" in str(e):  # pipeline_jobs_open_idx
            return False
        raise


def go_ahead(draft: dict) -> "tuple[dict, str]":
    """Open the case for this bid, or find / reopen the one it has. -> (case, 'new' | 'open' | 'reopened')"""
    draft = dict(draft)
    if key := draft.pop("card_key", None):
        source, _, external = key.partition(":")
        row = store._req("GET", "bids", params={"source_id": f"eq.{source}", "external_id": f"eq.{external}", "select": "id"})
        draft["bid_id"] = row[0]["id"] if row else None
    made = store._req("POST", "bid_cases", params={"on_conflict": "bid_ref"}, body=draft,
                      prefer="resolution=ignore-duplicates,return=representation")
    case, how = (made[0], "new") if made else (find("bid_ref", draft["bid_ref"]), "open")
    if made:
        log(case["id"], "state", to="collecting")
    else:
        missing = {k: draft[k] for k in ("gem_id", "bid_id", "card_sid") if draft.get(k) and not case[k]}
        if missing:  # e.g. opened from the IIT card first, then from the GeM link
            store._req("PATCH", "bid_cases", params={"id": f"eq.{case['id']}"}, body=missing, prefer="return=minimal")
        if case["state"] in REOPENABLE and move(case["id"], REOPENABLE, "collecting", drop_reason=None):
            how = "reopened"
        case = find("id", case["id"])
    # 'collecting' also repairs a tap cut off between the case and its job; a newly learnt id opens the corrigendum
    if case["state"] == "collecting" or (not made and "gem_id" in missing and case["state"] not in CLOSED):
        enqueue(case["id"], "collect")
    return case, how


def record_file(case_id: int, kind: str, name: str, **fields) -> None:
    """Save what is known about a file. New content becomes a new version; a failed download never hides a good one."""
    rows = store._req("GET", "bid_files", params={"case_id": f"eq.{case_id}", "kind": f"eq.{kind}", "name": f"eq.{name}",
                                                  "select": "*", "order": "version.desc", "limit": "1"})
    old = rows[0] if rows else None
    if old and old["sha256"] and not fields.get("sha256"):
        return
    if old and (not old["sha256"] or old["sha256"] == fields["sha256"]):
        store._req("PATCH", "bid_files", params={"id": f"eq.{old['id']}"}, body=dict({"error": None}, **fields), prefer="return=minimal")
        return
    store._req("POST", "bid_files", prefer="return=minimal",
               body=dict(fields, case_id=case_id, kind=kind, name=name, version=old["version"] + 1 if old else 1))
    if old:
        set_file_status(old["id"], "outdated")


def set_file_status(file_id: int, status: str) -> None:
    store._req("PATCH", "bid_files", params={"id": f"eq.{file_id}"}, body={"status": status}, prefer="return=minimal")


def set_drive_file(file_id: int, drive_file_id: str) -> None:
    store._req("PATCH", "bid_files", params={"id": f"eq.{file_id}"}, body={"drive_file_id": drive_file_id}, prefer="return=minimal")


def now() -> str:
    """Whole seconds: Python 3.9 can't read back the fractions as Supabase writes them."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ── OEM requests ────────────────────────────────────────────────────────────
GIVEN_UP = ("skipped", "refused", "bounced")


def request(request_id: int) -> "dict | None":
    rows = store._req("GET", "oem_requests", params={"id": f"eq.{request_id}", "select": "*"})
    return rows[0] if rows else None


def requests(case_id: int) -> list:
    return store._req("GET", "oem_requests", params={"case_id": f"eq.{case_id}", "select": "*", "order": "id"})


def add_request(case_id: int, **fields) -> "dict | None":
    """None = this address was asked for this bid already."""
    rows = store._req("POST", "oem_requests", params={"on_conflict": "case_id,email"}, body=dict(fields, case_id=case_id),
                      prefer="resolution=ignore-duplicates,return=representation")
    return rows[0] if rows else None


def change_request(request_id: int, came_from: tuple, where: "dict | None" = None, **fields) -> "dict | None":
    """Change a request only if it still is as the button or job believes. None = it has moved on."""
    rows = store._req("PATCH", "oem_requests", body=fields, prefer="return=representation",
                      params={"id": f"eq.{request_id}", "status": f"in.({','.join(came_from)})", **{k: f"eq.{v}" for k, v in (where or {}).items()}})
    return rows[0] if rows else None


def awaiting_mail() -> list:
    """Requests of open cases that an email may still be about."""
    return store._req("GET", "oem_requests", params={"status": "in.(sent,replied,received)", "order": "id",
                                                     "select": "*,bid_cases!inner(state)", "bid_cases.state": f"not.in.({','.join(CLOSED)})"})


def seen_mail(case_ids: set) -> set:
    rows = store._req("GET", "bid_case_events", params={"kind": "eq.mail", "case_id": f"in.({','.join(map(str, case_ids))})", "select": "detail"})
    return {r["detail"]["id"] for r in rows}


# ── the worker's queue ──────────────────────────────────────────────────────
def _at(minutes: float = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def claim(kinds) -> "dict | None":
    """Take the next due job, or one whose worker was cut off."""
    now = _at()
    rows = store._req("GET", "pipeline_jobs", params={
        "kind": f"in.({','.join(kinds)})", "order": "run_after.asc,id.asc", "limit": "1", "select": "*",
        "or": f'(and(status.eq.queued,run_after.lte."{now}"),and(status.eq.running,lease_until.lt."{now}"))'})
    if not rows:
        return None
    got = store._req("PATCH", "pipeline_jobs", prefer="return=representation",
                     params={"id": f"eq.{rows[0]['id']}", "status": f"eq.{rows[0]['status']}", "attempts": f"eq.{rows[0]['attempts']}"},
                     body={"status": "running", "attempts": rows[0]["attempts"] + 1, "lease_until": _at(LEASE_MINUTES)})
    return got[0] if got else None


def finish(job: dict, status: str = "done", error: "str | None" = None) -> None:
    store._req("PATCH", "pipeline_jobs", params={"id": f"eq.{job['id']}"}, prefer="return=minimal",
               body={"status": status, "error": error, "finished_at": _at()})


def postpone(job: dict, minutes: float, error: str, counts: bool, **payload) -> None:
    """Back to the queue. counts=False: waiting for something, not a failed attempt."""
    store._req("PATCH", "pipeline_jobs", params={"id": f"eq.{job['id']}"}, prefer="return=minimal",
               body={"status": "queued", "run_after": _at(minutes), "error": error[:300], "payload": dict(job["payload"], **payload),
                     "attempts": job["attempts"] if counts else job["attempts"] - 1})


def release_jobs() -> None:
    """At worker start: whatever was running belonged to a worker that no longer exists."""
    store._req("PATCH", "pipeline_jobs", params={"status": "eq.running"}, body={"status": "queued"}, prefer="return=minimal")
