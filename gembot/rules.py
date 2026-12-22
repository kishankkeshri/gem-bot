"""Deterministic eligibility rules. GREEN = realistic now, AMBER = fixable steps, RED = not realistic now.

The rules here encode what we learned about GeM / institute tenders; an AI pass may add reasons
later but can never upgrade a rating set by these rules.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Optional

from gembot import emd
from gembot.parse_static import inr

ORDER = {"GREEN": 0, "AMBER": 1, "RED": 2, "SKIP": 3}


def _v(facts: dict, key: str):
    f = facts.get(key)
    return f["value"] if f else None


def end_date(facts: dict, listing_end: Optional[date]) -> Optional[date]:
    raw = _v(facts, "end_date")
    if raw:
        for fmt in ("%d-%m-%Y %H:%M:%S", "%d-%b-%Y %I:%M %p", "%d-%m-%Y", "%d.%m.%Y", "%d/%m/%Y"):
            try:
                return datetime.strptime(raw, fmt).date()
            except ValueError:
                pass
    return listing_end


def bid_kind(facts: dict, listing_category: str, title: str) -> str:
    """goods | services | works. A software *licence* purchase is goods even for a software firm."""
    text = f"{listing_category} {title} {_v(facts, 'item') or ''}".lower()
    if _v(facts, "works_signals") or listing_category.lower() in ("works", "work", "civil"):
        return "works"
    if _v(facts, "software_licence"):
        return "goods"
    if _v(facts, "kind") in ("goods", "services", "works"):  # AI-read, quote-verified
        return _v(facts, "kind")
    if _v(facts, "food_signals"):
        return "services"
    if _v(facts, "it_services") or any(w in text for w in ("service", "hiring", "manpower", "amc", "maintenance contract")):
        return "services"
    return "goods"


def rate(facts: dict, row: dict, entity: dict, today: date, closing_days: int = 3) -> dict:
    reasons, blockers, actions = [], [], []
    hard = False
    kind = bid_kind(facts, row.get("category", ""), row.get("title", ""))
    end = end_date(facts, row.get("listing_end_date"))

    if end and end < today:
        return {"entity": entity["id"], "rating": "SKIP", "kind": kind, "reasons": ["closed"], "blockers": [], "actions": []}

    # ── fit of the entity to the kind of bid ───────────────────────────────
    fits = set(entity.get("fits", []))
    if kind == "works":
        hard = True
        blockers.append("Works tender: needs completed similar work orders (80/50/40% rule) and bidding capacity")
        actions.append("Only via subcontracting under an established contractor")
    elif kind == "services" and not (fits & {"services", "it_services"}):
        hard = True
        blockers.append(f"{entity['name']} isn't set up for this kind of service")
    elif kind == "services" and "it_services" in fits and "services" not in fits and not _v(facts, "it_services"):
        hard = True
        blockers.append("Not a software/IT service")
    elif kind == "goods" and "goods_supply" not in fits:
        if _v(facts, "software_licence"):
            reasons.append("Software licence purchase = goods bid (reseller of the OEM's licence), not custom development")
            actions.append("Needs the software OEM's reseller authorisation")
        else:
            hard = True
            blockers.append(f"{entity['name']} isn't set up for goods supply")

    tt = _v(facts, "tender_type")
    if tt == "Limited":
        hard = True
        blockers.append("Limited tender: only vendors the buyer invited can bid")
    elif tt == "Single" and _v(facts, "allowed_sellers"):
        named = str(_v(facts, "allowed_sellers"))
        if _letters(entity["name"]) in _letters(named):  # "A K ENTERPRISES" may or may not be this firm
            actions.insert(0, f"Single tender for {named[:70]}: check that this is your firm")
        else:
            hard = True
            blockers.append(f"Single tender: only {named[:70]} may bid")
    elif tt == "Single" or _v(facts, "single_tender"):
        actions.insert(0, "Single-tender enquiry: meant for one OEM / its dealer - worth it only if you hold that OEM's dealer letter")
    read_doc = "doc_format" in facts and any(
        k in facts for k in ("end_date", "emd", "emd_required", "emd_exempt", "delivery_days", "bid_number", "summary"))
    if not read_doc:
        from gembot.sources.iitism import is_document
        has_doc = row.get("doc_url") and (row.get("source") != "iitism" or is_document(row.get("doc_url")))
        actions.append("Document not read automatically (scanned?) - open the link and check EMD / eligibility" if has_doc
                       else "No tender document published yet - get the NIT before deciding (EMD / eligibility unknown)")
    if _v(facts, "licence_signals") and not entity.get("licences"):
        hard = True
        blockers.append("Needs a licence you don't hold (drug / petroleum / scrap / IRDA insurer)")
    if _v(facts, "electrical_signals") and "electrical_contractor" not in entity.get("licences", []):
        hard = True
        blockers.append("Electrical installation: needs an electrical contractor licence")
    if _v(facts, "food_signals") and "fssai" not in entity.get("licences", []):
        actions.append("Canteen/catering: needs FSSAI licence and usually past catering experience")
    routine = {"pan", "gst", "gstin", "udyam", "msme", "pan card", "gst registration", "itr"}
    special = [x.strip() for x in str(_v(facts, "licences") or "").split(",") if x.strip().lower() not in routine and x.strip()]
    if special:
        actions.append(f"Document asks for: {', '.join(special)}")
    if _v(facts, "experience") and not _v(facts, "experience_signals") and not entity.get("past_govt_orders"):
        if relaxed(facts, entity, "experience") != "Complete":
            actions.append(f"Experience asked: {_v(facts, 'experience')[:120]}")

    # ── EMD: the owner puts no money in up front (gembot/emd.py) ──────────
    r = emd.finish(emd.route(facts, kind, entity, read_doc), facts)
    if r["money_in"] and entity.get("no_upfront_money"):
        hard = True
        blockers.insert(0, r["headline"].lstrip("❌ ").strip())
    elif r["money_in"]:
        actions.append(r["headline"].lstrip("❌ ").strip())
    elif r["code"] == "none":
        reasons.append("No EMD – no money in")
    elif r["code"] in ("service", "maker", "ask"):
        if r["steps"] and not r["headline"].startswith("✅"):
            actions[:0] = r["steps"]  # Udyam update / confirm with buyer: the first thing to do
        else:
            reasons.append(r["headline"].lstrip("✅ ").strip())
    elif r["code"] == "unknown" and read_doc:
        actions.append("EMD not stated - confirm in document")

    # ── OEM authorisation ──────────────────────────────────────────────────
    make = _v(facts, "make")
    if make and str(make).lower() not in ("as per scope of work", "refer annexure", "any"):
        have = any(str(make).lower() in o.lower() for o in entity.get("oem_authorisations", []))
        if not have:
            only = "Only " if _v(facts, "pac") else ""
            actions.insert(0, f"{only}{make} accepted - get an authorised-dealer letter from {make}")
    elif _v(facts, "oem_auth_required"):
        if entity.get("oem_authorisations"):
            reasons.append("OEM authorisation on file")
        else:
            actions.append("Get an OEM / authorised-dealer letter for the asked make")
    if _v(facts, "spec_in_buyer_doc"):
        reasons.append("Specs are in a separate buyer document - open it on GeM before quoting")

    # ── turnover & experience ──────────────────────────────────────────────
    relax_exp, relax_turnover = relaxed(facts, entity, "experience"), relaxed(facts, entity, "turnover")
    t_min = inr(_v(facts, "turnover_min")) if _v(facts, "turnover_min") else None
    # A GeM bid states its filters as fields; its boilerplate ("...Turn Over, Past Performance and
    # Project / Past Experience etc.") mentions experience in every bid, so text signals count only elsewhere.
    is_gem = _v(facts, "doc_format") == "GeM bid"
    exp = _v(facts, "experience_years") or _v(facts, "past_performance_pct") or \
        (None if is_gem else _v(facts, "experience_signals"))
    if (t_min and relax_turnover == "Complete") or (exp and relax_exp == "Complete"):
        reasons.append("Turnover/experience relaxed for MSE/startup - upload Udyam")
    if t_min and relax_turnover != "Complete" and t_min > entity.get("avg_turnover_3y_inr", 0):
        if relax_turnover == "Partial":
            actions.insert(0, f"Min avg turnover Rs {t_min:,.0f}, only partly relaxed for MSE - check the reduced figure in the bid")
        else:
            hard = True
            blockers.append(f"Min avg turnover Rs {t_min:,.0f}, no MSE relaxation (yours on file: "
                            f"Rs {entity.get('avg_turnover_3y_inr', 0):,.0f})")
    if exp and relax_exp != "Complete" and not entity.get("past_govt_orders"):
        if relax_exp == "Partial":
            actions.insert(0, "Past experience only partly relaxed for MSE - check what is still asked")
        else:
            need = ", ".join(x for x in (f"{_v(facts, 'experience_years')} yr" if _v(facts, "experience_years") else "",
                                         f"{_v(facts, 'past_performance_pct')}% of qty" if _v(facts, "past_performance_pct") else "") if x)
            if kind == "goods" and _v(facts, "oem_experience_ok"):
                # GeM: "the Bidder or its OEM ... {themselves or through reseller(s)}" - the OEM's record counts
                actions.insert(0, f"Experience ({need or 'asked'}), no MSE relaxation - GeM accepts the OEM's govt supply "
                                  "record: pick an OEM that sold this to govt/PSUs, get its POs + invoices and authorisation")
            else:
                hard = True
                blockers.append(f"Experience ({need or 'asked'}) needed, no MSE relaxation, no past orders"
                                + (" - services: only your own work counts" if kind == "services" else ""))
    if not (t_min or exp) and _v(facts, "mse_relax") == "Yes":
        reasons.append("MSE relaxation: Yes")

    if _v(facts, "iso_required"):
        actions.append("ISO 9001 asked - check if mandatory")

    if _v(facts, "mse_preference") == "Yes" and entity.get("mse") and (kind == "services" or r["code"] == "maker"):
        reasons.append("MSE purchase preference applies")

    rating = "RED" if hard else ("AMBER" if actions else "GREEN")
    if end and (end - today).days <= closing_days:
        reasons.insert(0, f"Closes in {(end - today).days} day(s)")
    return {"entity": entity["id"], "rating": rating, "kind": kind, "emd": r,
            "reasons": reasons[:3], "blockers": blockers, "actions": actions}


def relaxed(facts: dict, entity: dict, part: str) -> "str | None":
    """How far this firm is let off the 'experience' or 'turnover' demand: Complete | Partial | None."""
    levels = [_v(facts, f"{who}_relax_{part}") for who, has in (("mse", "mse"), ("startup", "dpiit_startup")) if entity.get(has)]
    return "Complete" if "Complete" in levels else "Partial" if "Partial" in levels else None


def firm_todo(entities: list[dict]) -> list[str]:
    """Steps a firm takes once, not per bid: shown in the day's header instead of on every card."""
    return [f"{e['name']}: finish the GeM profile (Beneficial Ownership) once - GeM bids need it"
            for e in entities if e["id"] == "A" and not e.get("gem_profile_complete")]


def _letters(text: str) -> str:
    return "".join(c for c in text.lower() if c.isalnum())


def best(analyses: list[dict]) -> dict:
    return sorted(analyses, key=lambda a: (ORDER[a["rating"]], len(a["blockers"]), len(a["actions"])))[0]
