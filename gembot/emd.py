"""EMD route: can this firm bid without putting money in, and what exactly does it take?

Goal set by the owner (1 Dec 2026): put no money in up front. Udyam says "manufacturing" and NIC
codes can be added to Udyam online any time, free. So for each bid the question is not only
"is there an EMD" but "which honest route avoids it":

  none      no EMD at all, or a Bid Security Declaration instead of money        -> no money
  service   MSE service provider (GeM GTC / GFR 170: service providers are exempt) -> no money,
            once Udyam carries a NIC code for this service
  maker     MSE manufacturer of the offered goods (traders are excluded)          -> no money,
            once Udyam carries the manufacturing NIC code AND you offer the goods as their maker
            (your own brand on GeM). Reselling another brand is trading - no exemption.
  ask       EMD asked, the document is silent on exemption (IIT ISM offline RFQs)  -> GFR 170 says
            registered MSEs are exempt; get it confirmed in writing before relying on it
  pay       exemption not allowed, or the buyer fixed someone else's brand        -> money needed
  unknown   no document read

Every decision cites the clause it came from (main bid PDF or a buyer attachment).
"""
from __future__ import annotations

import re
from typing import Optional

from gembot.parse_static import inr


def _v(facts: dict, k: str):
    f = facts.get(k)
    return f["value"] if f else None


def _cite(facts: dict, k: str) -> str:
    f = facts.get(k)
    if not f or not f.get("page"):
        return ""
    where = f.get("doc") or "bid"
    return f" ({where} p.{f['page']})"


def _nic_has(entity: dict, code: Optional[str]) -> bool:
    """A suggested 5-digit NIC is covered when Udyam already lists it or its 4-digit class."""
    if not code:
        return False
    have = [str(c) for c in entity.get("nic_codes", [])]
    return any(code.startswith(h) or h.startswith(code) for h in have)


GENERIC_MAKES = ("as per scope of work", "refer annexure", "any", "any make", "reputed make", "na", "n/a", "-")


def fixed_other_brand(facts: dict, entity: dict) -> Optional[str]:
    """The buyer named a brand (PAC / single-tender / make+model) that is not the firm's own."""
    make = _v(facts, "make")
    if not make or str(make).strip().lower() in GENERIC_MAKES:
        return None
    own = [b.lower() for b in entity.get("own_brands", [])]
    if any(o in str(make).lower() for o in own):
        return None
    if _v(facts, "pac") or _v(facts, "single_tender") or _v(facts, "tender_type") == "Single" or _v(facts, "model"):
        return str(make)
    return None


def route(facts: dict, kind: str, entity: dict, read_doc: bool) -> dict:
    """-> {code, money_in, amount, headline, steps[], why[]}"""
    amt = inr(_v(facts, "emd")) if _v(facts, "emd") else None
    nic = facts.get("nic_suggestion")
    nic_code = nic["value"] if nic else None
    nic_txt = f"NIC {nic_code} ({nic.get('title', '')[:60]})" if nic else "the NIC code for this item"
    steps: list[str] = []
    why: list[str] = []

    def out(code, money_in, headline):
        return {"code": code, "money_in": money_in, "amount": amt, "headline": headline, "steps": steps, "why": why}

    if not read_doc and not amt:
        steps.append("Get the NIT and check the EMD clause before deciding")
        return out("unknown", None, "❔ EMD unknown – no document read")

    if not amt and (_v(facts, "emd_required") == "No" or _v(facts, "emd_exempt")):
        return out("none", False, "✅ No EMD – no money in" + _cite(facts, "emd_required"))
    if _v(facts, "bid_security_declaration"):
        steps.append("Sign the Bid Security Declaration on letterhead instead of paying EMD")
        why.append("Bid Security Declaration accepted" + _cite(facts, "bid_security_declaration"))
        return out("none", False, "✅ Bid Security Declaration instead of EMD – no money in"
                   + _cite(facts, "bid_security_declaration"))
    if not amt:
        steps.append("EMD not stated – confirm in the document")
        return out("unknown", None, "❔ EMD not stated")

    a = f"Rs {amt:,.0f}"
    if not entity.get("mse"):
        return out("pay", True, f"❌ EMD {a} – firm is not an MSE")
    if _v(facts, "emd_exemption_allowed") == "No" or _v(facts, "emd_no_exemption"):
        k = "emd_exemption_allowed" if _v(facts, "emd_exemption_allowed") == "No" else "emd_no_exemption"
        why.append("Tender allows no EMD exemption" + _cite(facts, k))
        return out("pay", True, f"❌ EMD {a} – this tender gives no exemption{_cite(facts, k)}")

    can_edit = entity.get("udyam_nic_editable", False)
    covered = _nic_has(entity, nic_code)
    rule_k = next((k for k in ("mse_emd_makers_only", "emd_mse_exempt_text", "emd_exemption_allowed") if facts.get(k)), None)
    if rule_k:
        why.append("MSE exemption clause" + _cite(facts, rule_k))
    if _v(facts, "udyam_nic_required"):
        why.append("Udyam must show the NIC code of this item" + _cite(facts, "udyam_nic_required"))

    if kind == "services":
        if _v(facts, "not_own_make"):
            why.append("Specialised service: " + str(facts["not_own_make"].get("quote", ""))[:110])
            return out("pay", True, f"❌ EMD {a} – specialised service you can't render yourself")
        if covered:
            steps.append("Upload Udyam with the bid and claim MSE EMD exemption (service provider)")
            return out("service", False, f"✅ EMD {a} exempt – MSE service provider, Udyam covers it")
        if can_edit:
            steps.append(f"Add {nic_txt} to Udyam (services) – then claim MSE EMD exemption as service provider")
            return out("service", False, f"🟡 EMD {a} exempt after a Udyam update – add {nic_txt}")
        return out("pay", True, f"❌ EMD {a} – Udyam has no NIC for this service")

    if kind == "goods":
        other = fixed_other_brand(facts, entity)
        if other:
            why.append(f"Buyer fixed the brand {other}: you would be its reseller, and traders get no exemption")
            return out("pay", True, f"❌ EMD {a} – brand {other} is fixed; a reseller can't claim MSE exemption")
        if _v(facts, "software_licence"):
            why.append("Software licence: you would resell the OEM's licence - that is trading, not making")
            return out("pay", True, f"❌ EMD {a} – software licence resale; traders get no MSE exemption")
        if _v(facts, "not_own_make"):
            why.append("Not something you can make yourself: " + str(facts["not_own_make"].get("quote", ""))[:110])
            return out("pay", True, f"❌ EMD {a} – only the OEM / its dealer can supply this; resellers pay")
        if covered and entity.get("udyam_activity") == "manufacturing":
            steps.append("Offer it as your own make on GeM (your brand), upload Udyam, claim MSE EMD exemption")
            return out("maker", False, f"✅ EMD {a} exempt – as maker; Udyam already covers it")
        if can_edit and entity.get("udyam_activity") == "manufacturing":
            steps.append(f"Add {nic_txt} to Udyam (manufacturing)")
            steps.append("Offer the goods as their maker: your own brand on GeM (brand approval; some categories need a "
                         "vendor assessment) – reselling another brand is trading, no exemption")
            return out("maker", False, f"🟡 EMD {a} exempt only as maker – add {nic_txt} to Udyam, sell as your own make")
        return out("pay", True, f"❌ EMD {a} – traders get no MSE exemption on goods")

    return out("pay", True, f"❌ EMD {a} – works tenders: no MSE exemption route")


def finish(r: dict, facts: dict) -> dict:
    """Offline institute RFQs often ask EMD by DD and say nothing about MSEs: flag 'ask', not 'pay'."""
    if r["code"] in ("service", "maker") and not any(facts.get(k) for k in
                                                       ("mse_emd_makers_only", "emd_mse_exempt_text", "emd_exemption_allowed")):
        r = dict(r, code="ask", steps=r["steps"] + [
            "Document is silent on MSE exemption: email the purchase office citing GFR Rule 170 (registered MSEs "
            "are exempt from bid security) and get it in writing before bidding"])
        r["headline"] = r["headline"].replace("✅", "🟡") + " · ask buyer to confirm"
    return r


def epbg_note(facts: dict) -> Optional[str]:
    """Not up-front money, but money after winning: ePBG / performance security has no MSE exemption."""
    pct = _v(facts, "epbg_pct")
    if _v(facts, "epbg_required") == "No":
        return None
    if pct:
        try:
            if float(pct) == 0:
                return None
        except ValueError:
            pass
        return f"If you win: performance security {pct}% of order value (no MSE exemption), refunded after warranty"
    return None


def money_line(r: dict) -> str:
    return r["headline"]


_SPLIT = re.compile(r"(?<=[.;])\s+")
CLAUSE_RX = re.compile(r"EMD|Earnest Money|Bid Security|Udyam|NSIC|\bMSEs?\b|Micro and Small|exempt|traders?\b|manufactured by",
                       re.I)


def clauses(pages: list[str], labels: list[str], limit: int = 12) -> list[str]:
    """Every distinct sentence about EMD / MSE / exemption, with where it sits - for the evidence column."""
    out, seen = [], set()
    for text, lab in zip(pages, labels):
        for s in _SPLIT.split(text):
            if CLAUSE_RX.search(s) and 30 < len(s) < 600:
                key = re.sub(r"\W+", "", s.lower())[:120]
                if key not in seen:
                    seen.add(key)
                    out.append(f"[{lab}] {s.strip()}")
                    if len(out) >= limit:
                        return out
    return out
