"""Pipeline cases: one per bid you tapped Go ahead on. The only module that writes the pipeline tables.

Supabase is the working store here (unlike the daily run), so a failure is raised, never swallowed.
Every change is safe to repeat: a double tap finds the case already open and the job already queued.
"""
from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

from gembot import parse_static, pdf, state, store
from gembot.http import PoliteSession
from gembot.sources import gem

ROOT = Path(__file__).resolve().parents[1]
CLOSED = ("filed", "dropped", "expired")
REOPENABLE = ("dropped", "expired")
GEM_BID = r"GEM/\d{4}/B/\d+"


class NotABid(Exception):
    """The link or card does not lead to one clear bid. The message is shown in the chat."""


def enabled() -> bool:
    """PIPELINE=off (default) | test | live."""
    return os.environ.get("PIPELINE", "off").lower() in ("test", "live") and store.enabled()


# ── what a case is made from ────────────────────────────────────────────────
def _from_pages(pages: list) -> dict:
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
    doc = _from_pages(text.read_text().split("\n\f\n") if stem and text.exists() else [])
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
            doc = _from_pages(pdf.page_texts(pdf.save_pdf(r.content, Path(tmp) / "bid.pdf", url)))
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


# ── changing ────────────────────────────────────────────────────────────────
def log(case_id: int, kind: str, **detail) -> None:
    store._req("POST", "bid_case_events", body={"case_id": case_id, "kind": kind, "detail": detail}, prefer="return=minimal")


def move(case_id: int, came_from: tuple, to: str, **fields) -> bool:
    """Change state only if the case is still where the caller thinks it is. False = it has moved on."""
    if not store._req("PATCH", "bid_cases", params={"id": f"eq.{case_id}", "state": f"in.({','.join(came_from)})"},
                      body=dict(fields, state=to), prefer="return=representation"):
        return False
    log(case_id, "state", to=to)
    return True


def enqueue(case_id: "int | None", kind: str, key: str = "", **payload) -> bool:
    """False = the same job is already waiting or running."""
    try:
        store._req("POST", "pipeline_jobs", prefer="return=minimal",
                   body={"case_id": case_id, "kind": kind, "key": key, "payload": payload})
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
    if case["state"] == "collecting":  # also repairs a tap cut off between the case and its job
        enqueue(case["id"], "collect")
    return case, how
