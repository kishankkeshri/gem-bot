"""PDF -> per-page English text.

Primary extractor is pypdf on every machine, so the parsing patterns see the same text on the
Mac and the Pi. pdftotext (when installed) is a second reading used to fill fields the first
missed. Pages that carry no text (scanned annexures) are OCR'd one by one when tesseract exists.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from pypdf import PdfReader

_DEVANAGARI_TOKEN = re.compile(r"\S*[ऀ-ॿ]\S*")
EMPTY_PAGE_CHARS = 120     # below this a page is treated as an image
MAX_OCR_PAGES = 10         # bounded cost on the Pi


class NotAPdf(Exception):
    """The link answered with something else - typically an HTML page (a listing, a login or an error)."""


def is_pdf(data: bytes) -> bool:
    return b"%PDF" in data[:1024]


def is_pdf_file(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            return is_pdf(fh.read(1024))
    except OSError:
        return False


def save_pdf(data: bytes, dest: Path, url: str = "", content_type: str = "") -> Path:
    """Write `data` to `dest` only if it really is a PDF; never save an HTML page under a .pdf name."""
    if not is_pdf(data):
        head = data[:200].decode("utf-8", "replace").strip().lower()
        kind = "an HTML page" if "<html" in head or "<!doctype" in head else (content_type or "not a PDF")
        raise NotAPdf(f"{url or 'link'} returned {kind}, not a PDF")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    return dest


def mentions(pages: list[str], ref: str) -> bool:
    """Does the document carry its own tender / bid number? (Every real IIT ISM and GeM document does.)"""
    norm = lambda s: re.sub(r"[^a-z0-9]", "", s.lower())  # noqa: E731 - 'GEM/2026/B/1' vs 'GEM 2026 B 1'
    return bool(ref) and norm(ref) in norm(" ".join(pages))


def page_texts(path: Path) -> list[str]:
    try:
        pages = [clean(p.extract_text() or "") for p in PdfReader(str(path)).pages]
    except Exception:  # noqa: BLE001 - damaged PDF: fall back to poppler
        pages = alt_page_texts(path)
    empty = [i for i, t in enumerate(pages) if len(t) < EMPTY_PAGE_CHARS]
    if empty:
        for i, text in _ocr(path, empty[:MAX_OCR_PAGES]).items():
            if len(text) > len(pages[i]):
                pages[i] = text
    return pages


def alt_page_texts(path: Path) -> list[str]:
    """Second reading with poppler's pdftotext (layout mode keeps table rows on one line)."""
    if not shutil.which("pdftotext"):
        return []
    out = subprocess.run(["pdftotext", "-layout", str(path), "-"],
                         capture_output=True, text=True, timeout=120).stdout
    return [clean(p) for p in out.split("\f")]


def clean(text: str) -> str:
    """GeM documents are bilingual line by line; keep only the English so labels sit next to values."""
    text = text.replace("₹", "Rs ")  # keep the rupee sign's meaning before stripping non-ASCII
    text = _DEVANAGARI_TOKEN.sub(" ", text)
    text = text.replace("ﬁ", "fi").replace("ﬂ", "fl").replace("“", '"').replace("”", '"')
    text = re.sub(r"[^\x20-\x7E\n]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _ocr(path: Path, page_indexes: list[int]) -> dict[int, str]:
    if not page_indexes or not (shutil.which("pdftoppm") and shutil.which("tesseract")):
        return {}
    out: dict[int, str] = {}
    with tempfile.TemporaryDirectory() as tmp:
        for i in page_indexes:
            n = str(i + 1)
            subprocess.run(["pdftoppm", "-r", "200", "-gray", "-png", "-f", n, "-l", n, str(path), f"{tmp}/p{n}"],
                           capture_output=True, timeout=120)
            for img in Path(tmp).glob(f"p{n}*.png"):
                r = subprocess.run(["tesseract", str(img), "-", "-l", "eng"], capture_output=True, text=True, timeout=180)
                out[i] = clean(r.stdout)
                img.unlink()
    return out


def links(path: Path) -> list[str]:
    """Every hyperlink in the PDF, in page order (GeM bids link the buyer's ATC, spec and corrigendum files)."""
    out: list[str] = []
    try:
        for page in PdfReader(str(path)).pages:
            for a in page.get("/Annots") or []:
                uri = (a.get_object().get("/A") or {}).get("/URI")
                if uri and str(uri) not in out:
                    out.append(str(uri))
    except Exception:  # noqa: BLE001 - a damaged PDF simply has no readable links
        pass
    return out
