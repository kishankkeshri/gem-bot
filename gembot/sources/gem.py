"""GeM BidPlus public bid list (no login, no captcha).

How the public page works (bidplus.gem.gov.in/all-bids, read 2026-11-18):
  * the page embeds a per-session form token `csrf_bd_gem_nk`
  * it POSTs {payload: JSON, csrf_bd_gem_nk} to /all-bids-data, which returns Solr-style JSON
    (response.response.numFound / start / docs[]), 10 bids per page
  * the keyword box searches "Bid Number, Department, Ministry, Items, BOQ Title, Category,
    Consignee Location (City and State)" -> one fullText search per district name
  * each bid's document is public at /showbidDocument/<b_id>

robots.txt (same date) disallows only /resources/ and a few ePBG endpoints. We search once a day,
one request every few seconds, and confirm the region from the bid PDF's consignee PIN afterwards
(a keyword hit on "Bokaro" can also be a ministry or item name).
"""
from __future__ import annotations

import json
import re
import time

import requests
from datetime import datetime, timezone

from gembot.http import PoliteSession

NAME = "gem"
BASE = "https://bidplus.gem.gov.in"
MAX_PAGES_PER_PLACE = 60  # 600 per keyword; 20 Nov: Bokaro had 209, so 150 was cutting bids off


def _token(http: PoliteSession, tries: int = 1) -> str:
    """The page's form token. tries>1 at the start of a run: one dropped connection there used to
    cost the whole GeM run ("listing unreachable today", 6 and 9 Dec 2026)."""
    for attempt in range(tries):
        try:
            html = http.get(f"{BASE}/all-bids", retries=0).text
            break
        except Exception as e:  # noqa: BLE001
            if attempt == tries - 1:
                raise
            print(f"[gem] opening a session: {e.__class__.__name__} - retry {attempt + 1}/{tries - 1}", flush=True)
            http.s.cookies.clear()
            time.sleep(10 + 10 * attempt)
    m = re.search(r"'csrf_bd_gem_nk'\s*:\s*'([a-f0-9]+)'", html)
    if not m and "TSPD" in html:  # 9 Dec 2026: an F5 JavaScript bot check in front of the listing
        raise RuntimeError("GeM shows a bot-check page to automated readers - open GeM in a browser today")
    if not m:
        raise RuntimeError("form token not found on all-bids page - layout changed?")
    return m.group(1)


def _date(ms_or_iso) -> "datetime | None":
    if ms_or_iso in (None, ""):
        return None
    try:
        if isinstance(ms_or_iso, (int, float)):
            return datetime.fromtimestamp(ms_or_iso / 1000, tz=timezone.utc)
        return datetime.fromisoformat(str(ms_or_iso).replace("Z", "+00:00"))
    except ValueError:
        return None


def _dump(r) -> None:
    from pathlib import Path
    p = Path(__file__).resolve().parents[2] / "data" / "gem_last_response.txt"
    p.parent.mkdir(exist_ok=True)
    p.write_text(f"HTTP {r.status_code}\n{dict(r.headers)}\n\n{r.text[:20000]}")


def _first(v):
    return v[0] if isinstance(v, list) and v else v


class NoResults(Exception):
    """GeM answers HTTP 404 (not an empty list) when a keyword matches no ongoing bid (seen 2026-11-20)."""


PAGE_TRIES = 6  # since ~1 Dec 2026 GeM drops about half of all requests ("Remote end closed connection"),
                # whatever the pace: retry the one page that failed instead of restarting the keyword


def _page(http: PoliteSession, keyword: str, page: int, tok: list) -> dict:
    payload = {"page": page,
               "param": {"searchBid": keyword, "searchType": "fullText"},
               "filter": {"bidStatusType": "ongoing_bids", "byType": "all", "highBidValue": "",
                          "byEndDate": {"from": "", "to": ""}, "sort": "Bid-Start-Date-Latest"}}
    last = None
    for attempt in range(PAGE_TRIES):
        try:
            r = http.post(f"{BASE}/all-bids-data",
                          data={"payload": json.dumps(payload), "csrf_bd_gem_nk": tok[0]},
                          headers={"X-Requested-With": "XMLHttpRequest", "Referer": f"{BASE}/all-bids"}, retries=0)
            try:
                data = r.json()
            except ValueError:
                _dump(r)
                raise RuntimeError(f"all-bids-data did not return JSON (HTTP {r.status_code})")
            if data.get("code") != 200:
                _dump(r)
                raise RuntimeError(f"all-bids-data returned code {data.get('code')}")
            return data["response"]["response"]
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 404:
                raise NoResults(keyword) from None
            last = e
        except Exception as e:  # noqa: BLE001 - dropped connection, expired token, odd page
            last = e
        print(f"[gem] {keyword} page {page}: {last.__class__.__name__} - retry {attempt + 1}/{PAGE_TRIES - 1}", flush=True)
        time.sleep(5 + 5 * attempt)
        if attempt % 2 == 1:  # every second failure: a fresh session and form token
            try:
                http.s.cookies.clear()
                tok[0] = _token(http)
            except Exception as e2:  # noqa: BLE001
                print(f"[gem] token refresh failed: {e2.__class__.__name__}", flush=True)
    raise last  # type: ignore[misc]


class Partial(Exception):
    """A page failed PAGE_TRIES times: carries the bids already read and the page to resume from."""

    def __init__(self, cause: Exception, docs: list, page: int):
        super().__init__(f"{cause.__class__.__name__}: {cause}")
        self.cause, self.docs, self.page = cause, docs, page


def search(http: PoliteSession, keyword: str, tok: list, docs: "list | None" = None, page: int = 1) -> list[dict]:
    docs = list(docs or [])
    while page <= MAX_PAGES_PER_PLACE:
        try:
            resp = _page(http, keyword, page, tok)
        except NoResults:
            if page == 1:
                raise
            break  # ran past the last page
        except Exception as e:  # noqa: BLE001
            raise Partial(e, docs, page) from None
        docs += resp.get("docs", [])
        print(f"[gem] {keyword}: page {page}, {len(docs)}/{resp['numFound']}", flush=True)
        if resp["start"] + 10 >= resp["numFound"]:
            break
        page += 1
    return docs


def fetch(http: PoliteSession, places: list[str], failures: "list[str] | None" = None) -> list[dict]:
    """Search every place. A failing place is retried with a fresh session token, then reported and
    skipped - it never throws away the bids already collected for other places."""
    tok = [_token(http, tries=6)]
    by_id: dict[str, dict] = {}
    failed: list[str] = []
    partial: dict[str, Partial] = {}  # place -> what we got before a page gave up
    empty = 0
    in_a_row = 0
    results: list[tuple[str, list]] = []

    def one(place: str, resume: "Partial | None" = None):
        nonlocal empty
        try:
            return search(http, place, tok, *((resume.docs, resume.page) if resume else ()))
        except NoResults:
            empty += 1
            return []
        except Partial as e:
            print(f"[gem] {place}: gave up at page {e.page} ({str(e)[:80]}) - kept {len(e.docs)} bids", flush=True)
            partial[place] = e
        except Exception as e:  # noqa: BLE001
            print(f"[gem] {place}: gave up ({e.__class__.__name__}: {str(e)[:80]})", flush=True)
        return None

    for place in places:
        found = one(place)
        if found is None:
            failed.append(place)
            in_a_row += 1
            if in_a_row >= 4:  # GeM is down or blocking: stop asking, keep what we have
                failed += [p for p in places[places.index(place) + 1:]]
                break
            continue
        in_a_row = 0
        results.append((place, found))

    # Second pass: GeM's drops come in bursts - wait, open a fresh session, resume each failed
    # place from the page where it stopped.
    if failed:
        print(f"[gem] second pass in 90 s for: {', '.join(failed)}", flush=True)
        time.sleep(90)
        try:
            http.s.cookies.clear()
            tok[0] = _token(http, tries=4)
            again = []
            for place in failed:
                found = one(place, partial.pop(place, None))
                if found is None:
                    again.append(place)
                else:
                    results.append((place, found))
            failed = again
        except Exception as e:  # noqa: BLE001
            print(f"[gem] second pass: no session ({e.__class__.__name__})", flush=True)
    for place, p in partial.items():  # still incomplete: the newest bids we did read are kept
        results.append((place, p.docs))

    for place, found in results:
        print(f"[gem] {place}: {len(found)} ongoing bids", flush=True)
        for d in found:
            if _first(d.get("b_bid_type")) not in (1, None):  # 1 = bid; 2/5 = reverse auctions (values come as lists)
                continue
            bid_no = _first(d.get("b_bid_number"))
            if not bid_no or bid_no in by_id:
                continue
            end = _date(_first(d.get("final_end_date_sort")))
            category = _first(d.get("b_category_name")) or ""
            boq = _first(d.get("bbt_title")) or ""
            by_id[bid_no] = {
                "source": NAME,
                "external_id": bid_no,
                "category": "GeM",
                "title": f"{category} ({boq})" if boq else category,
                "doc_url": f"{BASE}/showbidDocument/{_first(d.get('b_id'))}",
                "listing_end_date": end.date() if end else None,
                "org": " / ".join(x for x in [_first(d.get("ba_official_details_minName")),
                                              _first(d.get("ba_official_details_deptName"))] if x),
                "location": place,
                "matched_keyword": place,
                "buyer_account": _first(d.get("b.b_created_by")),
                "qty": _first(d.get("b_total_quantity")),
            }
    if empty == len(places):  # every keyword "not found" means GeM itself is broken, not that nothing exists
        raise RuntimeError("every search returned 404 - GeM listing broken today")
    if failed and not by_id:
        raise RuntimeError(f"every search failed ({len(failed)} places)")
    if failed and failures is not None:
        part = [p for p in failed if p in partial and partial[p].docs]
        failures.append(f"gem: {len(failed)}/{len(places)} searches failed ({', '.join(failed[:8])}"
                        + ("…" if len(failed) > 8 else "") + ")"
                        + (f", partly read: {', '.join(part)}" if part else "") + " - retried at the next run")
    return list(by_id.values())
