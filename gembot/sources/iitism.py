"""IIT (ISM) Dhanbad tenders page: one public HTML table, no API."""
from __future__ import annotations

from datetime import datetime
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from gembot.http import PoliteSession

NAME = "iitism"
URL = "https://www.iitism.ac.in/tenders"
DOC_EXT = (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".zip", ".rar")


def is_document(url: "str | None") -> bool:
    """A link to an actual file. On 21 Nov 2026 AS-INS-161-26-27's 'Detail' link pointed back to this
    listing page, and a CPPP tender's to the eprocure.gov.in home page - neither is a tender document."""
    if not url:
        return False
    path = urlparse(url).path.lower().rstrip("/")
    return path.endswith(DOC_EXT) or "/storage/tenderdocuments/" in path


def doc_problem(url: "str | None") -> "str | None":
    """Why there is no document to read, in plain words for the card (None when there is one)."""
    if is_document(url):
        return None
    if not url or url.rstrip("/") == URL or urlparse(url).netloc.endswith("iitism.ac.in"):
        return "IIT ISM has not attached the NIT – its ‘Detail’ link goes back to the tenders list"
    if "eprocure.gov.in" in url:
        return "Published on CPPP (eprocure.gov.in) – search the tender number there"
    return f"the ‘Detail’ link is not a document ({url[:60]})"


def fetch(http: PoliteSession) -> list[dict]:
    soup = BeautifulSoup(http.get(URL).text, "html.parser")
    table = soup.find("table")
    if table is None:
        raise RuntimeError("tenders table not found - page layout changed?")
    rows = []
    for tr in table.find_all("tr")[1:]:
        tds = tr.find_all("td")
        if len(tds) < 6:
            continue
        link = tds[4].find("a")
        last = tds[5].get_text(strip=True)
        try:
            end = datetime.strptime(last, "%d-%m-%Y").date()
        except ValueError:
            end = None
        href = link["href"] if link and link.has_attr("href") else None
        rows.append({
            "portal_url": href,  # what the page linked to, kept for the card even when it is not a document
            "source": NAME,
            "external_id": tds[1].get_text(strip=True),
            "category": tds[2].get_text(strip=True),
            "title": " ".join(tds[3].get_text(" ", strip=True).split()),
            "doc_url": href if is_document(href) else None,
            "listing_end_date": end,
            "org": "IIT (ISM) Dhanbad",
            "location": "Dhanbad",
        })
    return rows
