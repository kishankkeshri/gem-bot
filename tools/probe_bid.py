"""Pipeline step 1: what does one GeM bid link to, and how many Gemini tokens is it?

    .venv/bin/python tools/probe_bid.py GEM/2026/B/8296956=10192381 [more ...] [--pdf-dir DIR]

Each bid is NUMBER=INTERNAL_ID. Sends nothing to Telegram or Supabase; results go to data/probe/ (gitignored).
GeM is asked one request at a time. A bot-check page stops every further GeM request, and files that
robots.txt disallows are listed but never downloaded.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import urllib.robotparser
import warnings
from concurrent.futures import ThreadPoolExecutor
from html import unescape
from pathlib import Path
from urllib.parse import urljoin, urlparse

warnings.filterwarnings("ignore", message=".*OpenSSL.*")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import requests  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

from gembot import pdf  # noqa: E402
from gembot.http import PoliteSession  # noqa: E402
from gembot.sources import gem  # noqa: E402

OUT = ROOT / "data" / "probe"
GEM_HOSTS = {"bidplus.gem.gov.in", "fulfilment.gem.gov.in", "admin.gem.gov.in"}


class BotCheck(RuntimeError):
    """GeM asked for a browser. Never worked around: the probe stops asking GeM."""


def kind(url: str) -> str:
    u = url.lower()
    for mark, name in (("corrigend", "corrigendum"), ("slafds", "ATC"), ("/bidding/excel/", "BOQ / price sheet (Excel)"),
                       ("/biddoc/", "buyer document"), ("/gtc/", "GeM general terms"), ("/bidsla/", "service agreement"),
                       ("downloadomppdfile", "policy memo")):
        if mark in u:
            return name
    return "Excel" if re.search(r"\.xlsx?($|\?)", u) else "other"


def has_content(name: str, html: str) -> bool:
    """GeM answers '0' for no corrigendum, and a page holding only the bid number for no representations."""
    if name == "representations":
        return "Query" in text_of(html)
    return html.strip() not in ("", "0")


class Robots:
    def __init__(self, http: PoliteSession):
        self.http, self.cache = http, {}

    def allowed(self, url: str) -> bool:
        p = urlparse(url)
        if p.netloc not in self.cache:
            rp = urllib.robotparser.RobotFileParser()
            try:
                rp.parse(self.http.get(f"{p.scheme}://{p.netloc}/robots.txt").text.splitlines())
            except requests.HTTPError as e:
                if e.response is None or e.response.status_code != 404:  # unknown rules: don't fetch
                    rp.disallow_all = True
                else:
                    rp.allow_all = True
            except requests.RequestException:
                rp.disallow_all = True
            self.cache[p.netloc] = rp
        return self.cache[p.netloc].can_fetch(self.http.s.headers["User-Agent"], url)


def checked(r: requests.Response) -> requests.Response:
    head = r.content[:200000]
    if b"TSPD" in head and b"csrf_bd_gem_nk" not in head and not pdf.is_pdf(r.content):
        raise BotCheck("GeM shows a bot-check page - stopped")
    return r


def html_links(html: str, base: str) -> list:
    found = re.findall(r"""(?:href|src)\s*=\s*["']([^"'#]+)["']""", html, re.I)
    return list(dict.fromkeys(urljoin(base, unescape(u)) for u in found if not u.lower().startswith(("javascript", "mailto"))))


def clause_ids(html: str) -> list:
    """Corrigendum entries whose changed terms open behind a 'view' click -> [(endpoint, id)]."""
    out = []
    for tag in re.findall(r"<[a-z][^>]*>", html, re.I):
        cls = re.search(r"""class\s*=\s*["']([^"']*)""", tag, re.I)
        num = re.search(r"""data-id\s*=\s*["']?(\d+)""", tag, re.I)
        names = cls.group(1).split() if cls else []
        if num and ("view_tc" in names or "view_tc_new" in names):
            out.append(("getPublicTchtml" if "view_tc" in names else "getDraftPublicTchtml", num.group(1)))
    return list(dict.fromkeys(out))


def text_of(html: str) -> str:
    html = re.sub(r"(?is)<(script|style).*?</\1>", " ", html)
    return pdf.clean(unescape(re.sub(r"<[^>]+>", " ", html)))


def probe(no: str, b_id: str, http: PoliteSession, robots: Robots, token: str, pdf_dir: "Path | None") -> dict:
    d = OUT / no.replace("/", "_")
    d.mkdir(parents=True, exist_ok=True)
    rec: dict = {"bid": no, "b_id": b_id, "links": [], "lookups": {}, "parts": [], "notes": []}
    post = {"csrf_bd_gem_nk": token}
    hdr = {"X-Requested-With": "XMLHttpRequest", "Referer": f"{gem.BASE}/all-bids"}

    doc = f"{gem.BASE}/showbidDocument/{b_id}"
    r = checked(http.get(doc, retries=4))
    main = pdf.save_pdf(r.content, d / "bid.pdf", doc, r.headers.get("Content-Type", ""))
    pages = pdf.page_texts(main)
    rec["id_confirmed"] = pdf.mentions(pages, no)
    if not rec["id_confirmed"]:
        rec["notes"].append("the document for this internal id does not mention the bid number - stopped")
        return rec
    rec["parts"].append({"name": "bid document", "file": str(main), "pages": len(pages), "chars": sum(map(len, pages))})
    saved = pdf_dir and pdf_dir / f"gem_{no.replace('/', '_')}.pdf"
    if saved and saved.exists():
        rec["text_same_as_saved_copy"] = pdf.page_texts(saved) == pages

    def lookup(name: str, call) -> "requests.Response | None":
        try:
            r = checked(call())
        except (requests.RequestException,) as e:
            rec["lookups"][name] = {"error": f"{e.__class__.__name__}: {str(e)[:120]}"}
            return None
        (d / f"{name}.txt").write_text(r.text)
        rec["lookups"][name] = {"status": r.status_code, "bytes": len(r.content)}
        return r

    u = f"{gem.BASE}/public-bid-other-details/{b_id}"
    r = lookup("other_details", lambda: http.post(u, post, hdr, retries=4))
    if r is not None:
        try:
            rec["lookups"]["other_details"]["answer"] = r.json()
        except ValueError:
            rec["lookups"]["other_details"]["answer"] = "not JSON"
    extra: list = []
    for name, url, call in (
            ("corrigendum", f"{gem.BASE}/bidding/bid/viewCorrigendum/{b_id}", lambda x: http.post(x, post, hdr, retries=4)),
            ("representations", f"{gem.BASE}/publish-representations/{b_id}", lambda x: http.get(x, retries=4))):
        r = lookup(name, lambda: call(url))
        if r is None:
            continue
        info = rec["lookups"][name]
        info.update(url=url, found=has_content(name, r.text), text=text_of(r.text)[:1500], links=html_links(r.text, url))
        extra += [(x, name) for x in info["links"]]
        if info["found"]:
            rec["parts"].append({"name": name, "text": text_of(r.text)})
        for endpoint, cid in clause_ids(r.text) if name == "corrigendum" else []:
            cu = f"{gem.BASE}/bidding/bid/{endpoint}/{cid}"
            c = lookup(f"corrigendum_{cid}", lambda: http.post(cu, post, hdr, retries=4))
            try:
                body = (c.json().get("bcm_txt") or "") if c is not None else ""
            except (ValueError, AttributeError):
                body = ""
                rec["notes"].append(f"corrigendum {cid}: unexpected answer, open the bid on GeM")
            if body:
                rec["parts"].append({"name": f"corrigendum {cid}", "text": text_of(body)})
                extra += [(x, "corrigendum") for x in html_links(body, cu)]

    for url, origin in [(x, "bid document") for x in pdf.links(main)] + extra:
        host = urlparse(url).netloc
        k = "corrigendum file" if origin == "corrigendum" else kind(url)
        link = {"kind": k, "url": url, "from": origin}
        rec["links"].append(link)
        if host not in GEM_HOSTS:
            link["fetched"] = "no: outside GeM"
        elif k in ("GeM general terms", "policy memo"):
            link["fetched"] = "no: same for every bid"
        elif not robots.allowed(url):
            link["fetched"] = "no: robots.txt disallows it"
        else:
            try:
                r = checked(http.get(url, retries=4))
                ctype = r.headers.get("Content-Type", "").split(";")[0]
                link.update(fetched="yes", type=ctype, bytes=len(r.content))
                n = len(rec["parts"])
                if pdf.is_pdf(r.content):
                    f = pdf.save_pdf(r.content, d / f"file{n}.pdf", url)
                    t = pdf.page_texts(f)
                    link["pages"] = len(t)
                    link["pages_without_text"] = sum(len(x) < pdf.EMPTY_PAGE_CHARS for x in t)
                    rec["parts"].append({"name": k, "file": str(f), "pages": len(t), "chars": sum(map(len, t))})
                elif "html" in ctype:
                    (d / f"file{n}.html").write_text(r.text)
                    rec["parts"].append({"name": k, "text": text_of(r.text)})
                else:
                    (d / f"file{n}.bin").write_bytes(r.content)
            except (requests.RequestException, pdf.NotAPdf) as e:
                link["fetched"] = f"failed: {e.__class__.__name__}: {str(e)[:100]}"
    return rec


def count(model: str, part: dict) -> dict:
    """Gemini's own countTokens (free, generates nothing). As text, and as the original PDF when there is one."""
    key = os.environ.get("GEMINI_DEEP_API_KEY") or os.environ["GEMINI_API_KEY"]

    def ask(p: dict):
        r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:countTokens",
                          headers={"x-goog-api-key": key}, json={"contents": [{"parts": [p]}]}, timeout=90)
        return r.json()["totalTokens"] if r.ok else f"HTTP {r.status_code}"

    out = {"name": part["name"]}
    if part.get("file"):
        out["text"] = ask({"text": "\n".join(f"[PAGE {i}]\n{t}" for i, t in enumerate(pdf.page_texts(Path(part["file"])), 1))})
        out["pdf"] = ask({"inline_data": {"mime_type": "application/pdf",
                                          "data": base64.b64encode(Path(part["file"]).read_bytes()).decode()}})
    else:
        out["text"] = ask({"text": part["text"]})
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("bids", nargs="+", metavar="NUMBER=ID")
    ap.add_argument("--pdf-dir", type=Path, help="folder with earlier copies, to see if the document changed")
    ap.add_argument("--model", default="")
    args = ap.parse_args()
    load_dotenv(ROOT / ".env")
    model = args.model or os.environ.get("GEMINI_DEEP_MODEL") or "gemini-pro-latest"
    http = PoliteSession(os.environ.get("HTTP_USER_AGENT", "GemBot/0.1"), max(4.0, float(os.environ.get("HTTP_MIN_DELAY_SECONDS", "3"))))
    recs, failed = [], False
    try:
        token, robots = gem._token(http, tries=4), Robots(http)
        for spec in args.bids:
            no, _, b_id = spec.partition("=")
            if not b_id.isdigit():
                ap.error(f"{spec}: expected NUMBER=INTERNAL_ID")
            print(f"[probe] {no}", flush=True)
            try:
                recs.append(probe(no, b_id, http, robots, token, args.pdf_dir))
            except (requests.RequestException, pdf.NotAPdf) as e:
                failed = True
                print(f"[probe] {no} failed: {e.__class__.__name__}: {str(e)[:150]}", flush=True)
    except (BotCheck, RuntimeError) as e:
        failed = True
        print(f"[probe] {e}", flush=True)
    with ThreadPoolExecutor(4) as pool:
        for rec in recs:
            rec["tokens"] = {"model": model, "parts": list(pool.map(lambda p: count(model, p), rec["parts"]))}
            (OUT / f"{rec['bid'].replace('/', '_')}.json").write_text(json.dumps(rec, indent=1))
            print(json.dumps({k: v for k, v in rec.items() if k != "parts"}, indent=1))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
