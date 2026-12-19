"""What GeM publishes about one bid: its document, the linked files, corrigendum and buyer answers.

The corrigendum and the answers are not in the bid PDF; the public list page reads them from separate
addresses by GeM's internal id. Files under GeM's /resources/ are fetched only here, for a bid the owner
tapped Go ahead on (owner's decision, 19 Dec 2026). A bot-check page stops everything; it is never worked around.
"""
from __future__ import annotations

import os
import re
from html import unescape
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse

import requests

from gembot import pdf
from gembot.http import PoliteSession
from gembot.sources import gem
from gembot.sources.iitism import DOC_EXT

MAX_FILE = 40 * 1024 * 1024
HOSTS = ("gem.gov.in", "iitism.ac.in")  # anything else is listed for the owner to open
SAME_FOR_EVERY_BID = ("/gtc/", "downloadomppdfile")
KINDS = (("slafds", "atc"), ("/bidding/excel/", "boq"), ("/biddoc/", "buyer_doc"), ("/bidsla/", "sla"))


class BotCheck(RuntimeError):
    """GeM asked for a browser."""


class TooBig(RuntimeError):
    pass


def _stop_at_bot_check(head: bytes) -> None:
    if b"TSPD" in head and b"csrf_bd_gem_nk" not in head and not pdf.is_pdf(head):
        raise BotCheck("GeM shows a bot-check page")


def text_of(html: str) -> str:
    html = re.sub(r"(?is)<(script|style).*?</\1>", " ", html)
    return pdf.clean(unescape(re.sub(r"<[^>]+>", " ", html)))


def allowed(url: str) -> bool:
    host = urlparse(url).hostname or ""
    return any(host == h or host.endswith("." + h) for h in HOSTS)


def links(bid_pdf: Path, pages: list) -> list:
    """-> [(kind, name, url)] for every file a bid document links to, named as the document names it."""
    text, out = " ".join(pages), []
    for url in pdf.links(bid_pdf):
        u = url.lower()
        kind = next((k for mark, k in KINDS if mark in u), None)
        if any(x in u for x in SAME_FOR_EVERY_BID) or not (kind or urlparse(u).path.endswith(DOC_EXT)):
            continue
        fixed = {"atc": "Buyer's ATC", "sla": "Service agreement"}.get(kind)
        out.append((kind or "buyer_doc", f"{fixed} ({_name(url)[-24:]})" if fixed else _name(url, text), url))
    return out


def _name(url: str, text: str = "") -> str:
    p = urlparse(url)
    base = (parse_qs(p.query).get("fileDownloadPath", [""])[0] or p.path).rstrip("/").rsplit("/", 1)[-1][-80:]
    m = re.search(rf"([A-Za-z][^:/]{{2,70}}?)\s*[:-]\s*{re.escape(base)}", text) if "." in base else None
    label = re.sub(r"^.*\b(?:pdf|xlsx?|docx?|zip)\s+", "", m.group(1), flags=re.I).strip() if m else ""
    return f"{label} ({base})" if label else base


def end_from(corrigendum: str) -> "str | None":
    """The end date set by the newest entry (GeM prints Indian time)."""
    found = re.findall(r"Modified On:\s*([\d-]+ [\d:]+)\s*Bid extended to\s*([\d-]+) ([\d:]+)", corrigendum)
    return "{1}T{2}+05:30".format(*max(found)) if found else None


def only_dates(corrigendum: str) -> bool:
    rest = re.sub(r"Corrigendum Details|Modified On:|Bid extended to|Bid Opening Date:|\(Auto Extension\)|View\(s\)|[\d:-]+", "", corrigendum)
    return not re.search(r"\w", rest)


class Gem:
    """GeM requests for one case, one at a time. `before` runs ahead of each (it may raise to make the job wait)."""

    def __init__(self, before=lambda: None, http: "PoliteSession | None" = None):
        self.http = http or PoliteSession(os.environ.get("HTTP_USER_AGENT", "GemBot/0.1"), 4.0)
        self.before, self.token = before, ""

    def download(self, url: str, dest: Path) -> Path:
        self.before()
        dest.parent.mkdir(parents=True, exist_ok=True)
        for attempt in range(3):
            size, head = 0, b""
            try:
                with self.http.get(url, retries=4, stream=True) as r, open(dest, "wb") as out:
                    for chunk in r.iter_content(65536):
                        size += len(chunk)
                        if size > MAX_FILE:
                            raise TooBig(f"larger than {MAX_FILE // 2**20} MB")
                        head += chunk if len(head) < 200_000 else b""
                        out.write(chunk)
                break
            except requests.exceptions.ChunkedEncodingError:  # cut off half way
                if attempt == 2:
                    raise
        _stop_at_bot_check(head)
        return dest

    def _post(self, path: str) -> requests.Response:
        self.before()
        if not self.token:
            try:
                self.token = gem._token(self.http, tries=4)
            except RuntimeError as e:
                raise BotCheck(str(e)) if "bot-check" in str(e) else e
        r = self.http.post(f"{gem.BASE}/{path}", {"csrf_bd_gem_nk": self.token},
                           {"X-Requested-With": "XMLHttpRequest", "Referer": f"{gem.BASE}/all-bids"}, retries=4)
        _stop_at_bot_check(r.content[:200_000])
        return r

    def corrigendum(self, gem_id: int) -> "tuple[str, list]":
        """-> (text, [(kind, name, url)]); ('', []) when there is none."""
        html = self._post(f"bidding/bid/viewCorrigendum/{gem_id}").text
        if html.strip() in ("", "0"):
            return "", []
        text, files = [text_of(html)], []
        for endpoint, cid in _clause_ids(html):  # changed terms open behind a click
            try:
                body = self._post(f"bidding/bid/{endpoint}/{cid}").json().get("bcm_txt") or ""
            except (ValueError, AttributeError):
                body = "could not be read - open the corrigendum on GeM"
            text.append(f"Changed terms {cid}: {text_of(body)}")
            urls = re.findall(r"""href\s*=\s*["']([^"'#]+)["']""", body, re.I)
            files += [("corrigendum_file", _name(u), u) for u in (urljoin(gem.BASE, unescape(x)) for x in urls) if u.startswith("http")]
        return "\n".join(text), files

    def answers(self, gem_id: int) -> str:
        """The buyer's published answers to bidders; a page with only the bid number means none."""
        self.before()
        r = self.http.get(f"{gem.BASE}/publish-representations/{gem_id}", retries=4)
        _stop_at_bot_check(r.content[:200_000])
        text = text_of(r.text)
        return text if "Query" in text else ""


def _clause_ids(html: str) -> list:
    out = []
    for tag in re.findall(r"<[a-z][^>]*>", html, re.I):
        cls = re.search(r"""class\s*=\s*["']([^"']*)""", tag, re.I)
        num = re.search(r"""data-id\s*=\s*["']?(\d+)""", tag, re.I)
        names = cls.group(1).split() if cls else []
        if num and ("view_tc" in names or "view_tc_new" in names):
            out.append(("getPublicTchtml" if "view_tc" in names else "getDraftPublicTchtml", num.group(1)))
    return list(dict.fromkeys(out))
