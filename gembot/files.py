"""A case's files on disk: what type a file really is, its text page by page, and where it is kept.

    data/cases/<case id>/<kind>_<hash>.<type>        the original
    data/cases/<case id>/<kind>_<hash>.<type>.json   {"pages": [...], "scanned": [...], "unread": [...]}

Pages are counted from 1. 'scanned' pages came from OCR, so a quote from them is less certain;
'unread' pages gave no text at all. A sheet of a workbook counts as a page.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from pypdf import PdfReader

from gembot import cases, gem_files, pdf

CASES = cases.ROOT / "data" / "cases"
OURS = ("draft", "paper", "signed")  # kinds of file the bot makes: forms filled, copies of certificates, forms signed
MAX_ROWS = 3000            # per sheet
MAX_MEMBERS = 40           # in a zip
MAX_UNZIPPED = 100 * 1024 * 1024
BY_HAND = "this type can't be read automatically – open it yourself"


def sniff(path: Path) -> str:
    """From the content, not the name."""
    with open(path, "rb") as f:
        head = f.read(4096)
    if head.startswith(b"PK"):  # before PDF: a zip can show a PDF's marker from a file inside it
        try:
            with zipfile.ZipFile(path) as z:
                names = z.namelist()
        except zipfile.BadZipFile:
            return "bin"
        return "xlsx" if "xl/workbook.xml" in names else "docx" if "word/document.xml" in names else "zip"
    if pdf.is_pdf(head):
        return "pdf"
    if re.match(rb"\s*<(!doctype|html|\w+)", head, re.I):
        return "html"
    if head.startswith(b"\xd0\xcf\x11\xe0"):
        return "old-office"
    return "txt" if head and b"\0" not in head and path.suffix == ".txt" else "bin"


def read(path: Path) -> dict:
    kind, out = sniff(path), {"pages": [], "scanned": [], "unread": []}
    if kind == "pdf":
        try:
            bare = [i for i, p in enumerate(PdfReader(str(path)).pages, 1) if len(pdf.clean(p.extract_text() or "")) < pdf.EMPTY_PAGE_CHARS]
        except Exception:  # noqa: BLE001 - damaged or locked; page_texts has a second reader
            bare = []
        out["pages"] = pdf.page_texts(path)
        out["unread"] = [i for i, t in enumerate(out["pages"], 1) if len(t) < pdf.EMPTY_PAGE_CHARS]
        out["scanned"] = [i for i in bare if i not in out["unread"]]
    elif kind == "xlsx":
        out["pages"] = _sheets(path)
    elif kind == "docx":
        out["pages"] = [_docx(path)]
    elif kind == "html":
        out["pages"] = [gem_files.text_of(path.read_text(errors="replace"))]
    elif kind == "txt":
        out["pages"] = [path.read_text()]
    return out


def _sheets(path: Path) -> list:
    from openpyxl import load_workbook
    with open(path, "rb") as f:  # a file object: given a path, openpyxl insists on the right file name
        book, pages = load_workbook(f, read_only=True, data_only=True), []
        for ws in book.worksheets:
            rows = []
            for n, row in enumerate(ws.iter_rows(max_row=MAX_ROWS, max_col=60, values_only=True), 1):
                cells = [pdf.clean(str(c)) for c in row if c not in (None, "")]
                if any(cells):
                    rows.append(f"{n}: " + " | ".join(cells))
            pages.append(f"Sheet {pdf.clean(ws.title)}\n" + "\n".join(rows))
        return pages


def _docx(path: Path) -> str:
    w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    with zipfile.ZipFile(path) as z:
        if z.getinfo("word/document.xml").file_size > MAX_UNZIPPED:
            raise ValueError("document too large")
        root = ElementTree.fromstring(z.read("word/document.xml"))
    return "\n".join(filter(None, (pdf.clean("".join(t.text or "" for t in p.iter(w + "t"))) for p in root.iter(w + "p"))))


def unzip(path: Path, dest: Path) -> list:
    """-> [(name inside, file)]. Names never decide where a file lands."""
    with zipfile.ZipFile(path) as z:
        members = [m for m in z.infolist() if not m.is_dir()]
        if len(members) > MAX_MEMBERS or sum(m.file_size for m in members) > MAX_UNZIPPED:
            raise ValueError("zip too large")
        out = []
        for i, m in enumerate(members):
            f = dest / f"member{i}"
            with z.open(m) as src, open(f, "wb") as dst:
                shutil.copyfileobj(src, dst)
            out.append((m.filename, f))
        return out


def keep(case_id: int, kind: str, name: str, tmp: Path, url: "str | None" = None) -> bool:
    """Read a fetched file, move it into the case and record it. -> did its content change?"""
    have = {(f["kind"], f["name"]): f for f in cases.files(case_id)}
    ext = sniff(tmp)
    try:  # one damaged file must never cost the others
        inside = unzip(tmp, tmp.parent) if ext == "zip" else None
        doc = None if inside else read(tmp)
    except Exception as e:  # noqa: BLE001
        return _unreadable(case_id, kind, name, tmp, url, f"damaged, locked or too large ({e.__class__.__name__}) – open it yourself")
    if inside:
        return any([keep(case_id, kind, f"{name[:80]}: {inner[-100:]}", f, url) if sniff(f) != "zip" else
                    _unreadable(case_id, kind, f"{name[:80]}: {inner[-100:]}", f, url, "a zip inside a zip – open it yourself")
                    for inner, f in inside])
    text = "".join(doc["pages"]).strip()
    if not text:
        return _unreadable(case_id, kind, name, tmp, url,
                           "scanned, and no text could be read" if ext == "pdf" and doc["pages"] else BY_HAND)
    old = have.get((kind, name))
    if old and old["path"] and old["sha256"] and not doc["scanned"] and not doc["unread"] and load(case_id, old)["pages"] == doc["pages"]:
        return False  # GeM may rebuild a PDF: same words, other bytes
    sha, rel = _place(case_id, kind, tmp, ext)
    _durable(CASES / str(case_id) / f"{rel}.json", json.dumps(doc).encode())
    cases.record_file(case_id, kind, name, source_url=url, sha256=sha, path=rel, pages=len(doc["pages"]),
                      status="partly_read" if doc["unread"] else "read")
    return not (old and old["sha256"] == sha)


def save(case_id: int, kind: str, made: dict) -> bool:
    """Record what the bot made itself: {name: bytes} is now everything of this kind. -> did anything change?"""
    have = {f["name"]: f for f in cases.files(case_id) if f["kind"] == kind}
    for name, data in made.items():
        with tempfile.NamedTemporaryFile(dir=CASES, delete=False) as tmp:
            tmp.write(data)
        sha, rel = _place(case_id, kind, Path(tmp.name), "pdf")
        if name not in have or have[name]["sha256"] != sha:
            cases.record_file(case_id, kind, name, sha256=sha, path=rel, status="read")
    gone = [f for name, f in have.items() if name not in made]
    for f in gone:
        cases.set_file_status(f["id"], "outdated")
    return {n: f["sha256"] for n, f in have.items()} != {n: hashlib.sha256(d).hexdigest() for n, d in made.items()}


def _unreadable(case_id: int, kind: str, name: str, tmp: Path, url, why: str) -> bool:
    sha, rel = _place(case_id, kind, tmp, sniff(tmp))
    old = next((f for f in cases.files(case_id) if (f["kind"], f["name"]) == (kind, name)), None)
    cases.record_file(case_id, kind, name, source_url=url, sha256=sha, path=rel, status="unsupported", error=why)
    return not (old and old["sha256"] == sha)


def _place(case_id: int, kind: str, tmp: Path, ext: str) -> "tuple[str, str]":
    data = tmp.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    rel = f"{kind}_{sha[:16]}.{ext}"
    _durable(CASES / str(case_id) / rel, data)
    tmp.unlink()
    return sha, rel


def intact(case_id: int, row: dict) -> bool:
    """The saved copy is whole: not empty, and its text (for a file that was read) can be loaded."""
    f = CASES / str(case_id) / (row["path"] or "")
    if not row["path"] or not f.is_file() or f.stat().st_size == 0:
        return False
    if row["status"] not in ("read", "partly_read"):
        return True
    try:
        json.loads((f.parent / f"{f.name}.json").read_text())
        return True
    except (OSError, ValueError):
        return False


def _nothing() -> dict:
    return {"pages": [], "scanned": [], "unread": []}


def _durable(path: Path, data: bytes) -> None:
    """Whole or not at all: the Pi may lose power mid-write (24 Dec 2026 left four empty files that broke a case's reading)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    with open(part, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(part, path)


def load(case_id: int, row: dict) -> dict:
    """The saved text of a file; empty when it was never read, or when what was saved is damaged (the next fetch writes it again)."""
    f = CASES / str(case_id) / f"{row['path']}.json"
    try:
        return json.loads(f.read_text()) if row["path"] and f.exists() else _nothing()
    except ValueError:
        return _nothing()
