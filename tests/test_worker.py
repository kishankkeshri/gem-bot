"""The worker and the file collector, against a fake GeM. Run with tests/run.sh."""
import io
import json
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import offline  # noqa: F401 - first
from offline import chat
import requests

import bot
import worker
from gembot import casecard, cases, files, gem_files, store

B = "https://bidplus.gem.gov.in"
SOON = datetime.now(worker.IST) + timedelta(days=9)
WORDS = "The bidder must read every clause of this document with care before quoting. " * 3


def make_pdf(pages, uris=()):
    """A real PDF with text and links (an empty string gives a page without text, like a scan)."""
    objs, kids = ["", "", "<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"], []
    for n, text in enumerate(pages):
        lines = [text[i:i + 90] for i in range(0, len(text), 90)]
        stream = "BT /F1 9 Tf 20 800 Td 11 TL " + " ".join(f"({x}) Tj T*" for x in (
            s.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)") for s in lines)) + " ET"
        notes = "".join(f"<</Type/Annot/Subtype/Link/Rect[0 0 9 9]/A<</S/URI/URI({u})>>>>" for u in (uris if n == 0 else ()))
        objs.append(f"<</Length {len(stream)}>>stream\n{stream}\nendstream")
        objs.append(f"<</Type/Page/Parent 2 0 R/MediaBox[0 0 600 820]/Resources<</Font<</F1 3 0 R>>>>/Contents {len(objs)} 0 R/Annots[{notes}]>>")
        kids.append(f"{len(objs)} 0 R")
    objs[0], objs[1] = "<</Type/Catalog/Pages 2 0 R>>", f"<</Type/Pages/Count {len(kids)}/Kids[{' '.join(kids)}]>>"
    out, at = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        at.append(len(out))
        out += f"{i} 0 obj{o}endobj\n".encode()
    table = "".join(f"{a:010d} 00000 n \n" for a in at)
    return out + f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n{table}trailer<</Size {len(objs) + 1}/Root 1 0 R>>\nstartxref\n{len(out)}\n%%EOF".encode()


def make_xlsx(rows):
    from openpyxl import Workbook
    wb = Workbook()
    [wb.active.append(r) for r in rows]
    f = io.BytesIO()
    wb.save(f)
    return f.getvalue()


def make_zip(**members):
    f = io.BytesIO()
    with zipfile.ZipFile(f, "w") as z:
        [z.writestr(k.replace("__", "/").replace("_dot_", "."), v) for k, v in members.items()]
    return f.getvalue()


class FakeGem:
    """Answers like PoliteSession. Values: bytes/str = body, int = HTTP error, an exception = raised, list = one per call."""

    def __init__(self, **kw):
        self.pages, self.asked = {f"{B}/all-bids": "'csrf_bd_gem_nk' : 'abc123'"}, []

    def get(self, url, retries=2, **kw):
        self.asked.append(url)
        got = self.pages[url]
        if isinstance(got, list):
            got = got.pop(0)
        if isinstance(got, Exception):
            raise got
        r = requests.Response()
        r.status_code = got if isinstance(got, int) else 200
        r.raw = io.BytesIO(got.encode() if isinstance(got, str) else got if isinstance(got, bytes) else b"")
        if r.status_code >= 400:
            raise requests.HTTPError("x", response=r)
        return r

    def post(self, url, data, headers=None, retries=2):
        assert data == {"csrf_bd_gem_nk": "abc123"}
        return self.get(url)


class Worker(unittest.TestCase):
    ref = 1000

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.gem, self.said = FakeGem(), []
        for target, name, new in ((files, "CASES", Path(tmp.name) / "cases"), (worker, "wait_for_daily_run", lambda: None),
                                  (gem_files, "PoliteSession", lambda *a: self.gem), (worker, "HANDLERS", {"collect": worker.collect}),
                                  (worker, "say", lambda text, buttons=None, reply_to=None: self.said.append((text, buttons)))):
            p = mock.patch.object(target, name, new)
            p.start()
            self.addCleanup(p.stop)
        store._req("PATCH", "pipeline_jobs", params={"status": "in.(queued,running)"}, body={"status": "cancelled"})
        chat.clear()
        Worker.ref += 1
        self.no, self.id = f"GEM/2026/B/{Worker.ref}", Worker.ref
        self.up = f"{B}/resources/upload_nas/x/bidding"
        self.files = {f"{self.up}/biddoc/bid-{self.id}/11.pdf": make_pdf(["Scope: ten banners. " + WORDS]),
                      f"{self.up}/excel/bid-{self.id}/22.xlsx": make_xlsx([["Item", "Qty", "Rate"], ["Banner", 10, None]])}
        self.gem.pages.update(self.files)
        self.gem.pages.update({f"{B}/bidding/bid/viewCorrigendum/{self.id}": "0",
                               f"{B}/publish-representations/{self.id}": f"<p>Bid No: {self.no}</p>"})
        self.publish()

    def publish(self, end=SOON, urls=None, more=""):
        text = (f"Bid Details /Bid End Date/Time {end:%d-%m-%Y %H:%M:%S} /Bid Opening /Item Category Flex Printing /Document required "
                f"from seller PAN /Scope of Work: 11.pdf Bid Number : {self.no} Dated : 01-12-2026 {more} " + WORDS)
        self.gem.pages[f"{B}/showbidDocument/{self.id}"] = make_pdf([text], urls if urls is not None else list(self.files))

    def open(self, **kw):
        return cases.go_ahead(dict({"bid_ref": self.no, "gem_id": self.id, "title": "Flex", "doc_url": f"{B}/showbidDocument/{self.id}"}, **kw))[0]

    def work(self, hurry=True):
        """Run what is due; hurry = don't wait for retry times."""
        for _ in range(12):
            if hurry:
                store._req("PATCH", "pipeline_jobs", params={"status": "eq.queued"}, body={"run_after": "2020-01-01T00:00:00Z"})
            job = cases.claim(worker.HANDLERS)
            if not job:
                return
            worker.run(job)

    def rows(self, case):
        return {f["name"]: f for f in cases.files(case["id"])}

    def state(self, case):
        return cases.find("id", case["id"])["state"]

    def again(self, case):
        cases.enqueue(case["id"], "collect", quiet=True)
        self.said.clear()
        chat.pings.clear()
        self.work()

    # ── the ordinary case ──
    def test_collects_everything_and_hands_over_to_the_reader(self):
        case = self.open()
        self.work()
        rows = self.rows(case)
        self.assertEqual(sorted(rows), ["22.xlsx", "Bid document", "Scope of Work (11.pdf)"])
        self.assertTrue(all(f["status"] == "read" for f in rows.values()))
        self.assertIn("2: Banner | 10", files.load(case["id"], rows["22.xlsx"])["pages"][0])
        self.assertEqual(self.state(case), "reading")
        self.assertEqual([j["kind"] for j in store._req("GET", "pipeline_jobs", params={"case_id": f"eq.{case['id']}", "status": "eq.queued"})], ["read"])
        self.assertEqual(self.said, [])  # the card says it
        self.assertIn("Reading the documents", chat.card(case["id"])[0])

    def test_morning_check_is_silent_and_cheap_when_nothing_changed(self):
        case = self.open()
        self.work()
        self.gem.asked.clear()
        self.again(case)
        self.assertEqual((self.said, chat.pings), ([], []))
        self.assertFalse([u for u in self.gem.asked if "/resources/" in u])

    def test_a_file_cut_off_by_a_power_cut_is_written_again(self):
        case = self.open()
        self.work()
        row = self.rows(case)["Scope of Work (11.pdf)"]
        saved = files.CASES / str(case["id"]) / f"{row['path']}.json"
        good = files.load(case["id"], row)
        saved.write_text("")  # what the Pi left on 24 Dec 2026
        self.assertEqual(files.load(case["id"], row)["pages"], [])  # damaged = never read, no crash
        self.again(case)
        self.assertEqual(files.load(case["id"], self.rows(case)["Scope of Work (11.pdf)"]), good)
        self.assertFalse(list((files.CASES / str(case["id"])).glob("*.part")))

    # ── dates ──
    def corrigendum(self, text):
        self.gem.pages[f"{B}/bidding/bid/viewCorrigendum/{self.id}"] = text

    def test_extension_beats_the_pdf_and_starts_no_new_read(self):
        case = self.open()
        self.work()
        later = SOON + timedelta(days=5)
        cases.move(case["id"], ("reading",), "ready")
        self.corrigendum(f"<b>Corrigendum Details</b> Modified On: 2026-11-13 15:30:55 Bid extended to {SOON:%Y-%m-%d} 15:00:00 (Auto Extension) "
                         f"Bid Opening Date: {SOON:%Y-%m-%d} 16:00:00 Modified On: 2026-12-01 09:48:50 Bid extended to {later:%Y-%m-%d} 09:00:00 "
                         f"Bid Opening Date: {later:%Y-%m-%d} 10:00:00 View(s)")
        self.again(case)
        got = cases.find("id", case["id"])
        self.assertEqual(datetime.fromisoformat(got["end_at"]).astimezone(worker.IST).strftime("%Y-%m-%d %H"), f"{later:%Y-%m-%d} 09")
        self.assertEqual(got["state"], "ready")
        self.assertIn("end date is now", chat.pings[0])

    def test_changed_terms_are_fetched_and_read_again(self):
        case = self.open()
        self.work()
        cases.move(case["id"], ("reading",), "ready")
        self.corrigendum('Corrigendum Details Modified On: 2026-12-02 10:00:00 <a class="btn view_tc" data-id="77">View</a>')
        self.gem.pages[f"{B}/bidding/bid/getPublicTchtml/77"] = json.dumps({"bcm_txt": f"<p>EMD is now 5000</p><a href='{self.up}/biddoc/new.pdf'>file</a>"})
        self.gem.pages[f"{self.up}/biddoc/new.pdf"] = make_pdf([WORDS])
        self.again(case)
        self.assertEqual(self.state(case), "reading")
        self.assertIn("documents changed", chat.pings[0])
        rows = self.rows(case)
        self.assertIn("EMD is now 5000", files.load(case["id"], rows["Corrigendum"])["pages"][0])
        self.assertIn("new.pdf", rows)

    def test_change_seen_before_a_dropped_file_is_not_forgotten(self):
        case = self.open()
        self.work()
        cases.move(case["id"], ("reading",), "ready")
        new = f"{self.up}/biddoc/new.pdf"
        self.publish(urls=[*self.files, new], more="EMD is now 5000.")
        self.gem.pages[new] = [requests.ConnectionError("gone"), make_pdf([WORDS])]
        self.gem.pages[f"{B}/showbidDocument/{self.id}"] = [self.gem.pages[f"{B}/showbidDocument/{self.id}"]] * 2
        real = files.keep
        with mock.patch.object(files, "keep", side_effect=lambda cid, kind, name, *a: real(cid, kind, name, *a) and kind == "bid"):
            self.again(case)
        self.assertEqual(self.state(case), "reading")

    def test_closed_bid_expires_but_not_during_the_extension_window(self):
        self.publish(end=datetime.now(worker.IST) - timedelta(hours=1))
        case = self.open()
        self.work()
        self.assertEqual(self.state(case), "reading")
        self.publish(end=datetime.now(worker.IST) - timedelta(hours=5))
        self.again(case)
        self.assertEqual(self.state(case), "expired")
        self.assertIn("closed on", chat.pings[0])
        self.assertIn("Closed by the buyer", chat.card(case["id"])[0])
        self.assertEqual(self.open()["state"], "collecting")  # Go ahead again reopens it

    # ── changed and odd files ──
    def test_replaced_and_removed_files(self):
        case = self.open()
        self.work()
        new = f"{self.up}/biddoc/bid-{self.id}/33.pdf"
        self.gem.pages[new] = make_pdf(["Scope: twenty banners. " + WORDS])
        self.publish(urls=[new], more="Revised.")
        self.again(case)
        self.assertEqual(sorted(self.rows(case)), ["33.pdf", "Bid document"])
        self.assertEqual(self.rows(case)["Bid document"]["version"], 2)

    def test_odd_files(self):
        d = f"{self.up}/biddoc/"
        self.gem.pages.update({d + "a.zip": make_zip(in__b_dot_pdf=make_pdf([WORDS]), evil="x", __________etc__passwd="y", deep_dot_zip=make_zip(a="b")),
                               d + "old.xls": b"\xd0\xcf\x11\xe0" + b"\0" * 50, d + "scan.pdf": make_pdf(["", ""]),
                               d + "half.pdf": make_pdf([WORDS, ""]), d + "broken.pdf": b"%PDF-1.4 nonsense",
                               d + "word.docx": make_zip(word__document_dot_xml='<w:document xmlns:w="http://schemas.openxmlformats.org/'
                                                         'wordprocessingml/2006/main"><w:p><w:r><w:t>Annexure I</w:t></w:r></w:p></w:document>')})
        urls = [d + n for n in ("a.zip", "old.xls", "scan.pdf", "half.pdf", "broken.pdf", "word.docx")] + ["http://192.168.29.1/admin.pdf", "https://gem.gov.in.evil.com/x.pdf"]
        self.publish(urls=urls)
        case = self.open()
        with mock.patch.object(gem_files.pdf, "_ocr", lambda *a: {}):
            self.work()
        got = {k: v["status"] for k, v in self.rows(case).items()}
        self.assertEqual(got["a.zip: in/b.pdf"], "read")
        self.assertEqual(got["a.zip: deep.zip"], "unsupported")
        self.assertEqual((got["old.xls"], got["scan.pdf"], got["broken.pdf"], got["half.pdf"], got["word.docx"]),
                         ("unsupported", "unsupported", "unsupported", "partly_read", "read"))
        self.assertEqual((got["admin.pdf"], got["x.pdf"]), ("unsupported", "unsupported"))
        self.assertFalse([u for u in self.gem.asked if "192.168" in u or "evil" in u])
        inside = [p for p in files.CASES.rglob("*") if p.is_file()]
        self.assertTrue(all(p.parent == files.CASES / str(case["id"]) for p in inside), inside)
        self.assertEqual(self.state(case), "reading")

    def test_too_large_file(self):
        with mock.patch.object(gem_files, "MAX_FILE", 1500):
            self.files = {k: v for k, v in self.files.items() if k.endswith(".xlsx")}
            self.gem.pages[f"{B}/showbidDocument/{self.id}"] = make_pdf([f"Bid Number : {self.no}"], list(self.files))
            case = self.open()
            self.work()
        self.assertIn("larger than", self.rows(case)["22.xlsx"]["error"])

    # ── GeM misbehaving ──
    def test_dropped_file_is_retried_then_offered(self):
        url = next(iter(self.files))
        self.gem.pages[url] = requests.ConnectionError("gone")
        case = self.open()
        self.work()
        self.assertEqual(self.gem.asked.count(url), cases.MAX_ATTEMPTS)
        self.assertEqual(self.rows(case)["Scope of Work (11.pdf)"]["status"], "failed")
        text, buttons = chat.card(case["id"])
        self.assertIn("could not be fetched", text)
        self.assertIn("🔄 Retry files", buttons)
        self.assertIn("dropped the connection", casecard.details(casecard.look(case["id"])))
        self.assertEqual(self.state(case), "reading")  # the rest is read; the gap stays visible
        self.gem.pages[url] = self.files[url]
        self.assertIn("again", bot.case_action("collect", case["id"])[0])
        self.work()
        self.assertEqual(self.rows(case)["Scope of Work (11.pdf)"]["status"], "read")

    def test_bot_check_stops_everything_and_is_said_once(self):
        self.gem.pages[f"{B}/showbidDocument/{self.id}"] = "<html>TSPD</html>"
        case = self.open()
        for _ in range(5):
            store._req("PATCH", "pipeline_jobs", params={"status": "eq.queued"}, body={"run_after": "2020-01-01T00:00:00Z"})
            worker.run(cases.claim(worker.HANDLERS))
        self.assertEqual(len(self.said), 1)
        self.assertEqual(set(self.gem.asked), {f"{B}/showbidDocument/{self.id}"})
        job = store._req("GET", "pipeline_jobs", params={"case_id": f"eq.{case['id']}"})[0]
        self.assertEqual((job["status"], job["attempts"]), ("queued", 0))
        self.work(hurry=False)  # not due for 3 hours
        self.assertEqual(len(self.gem.asked), 5)

    def test_waits_for_the_daily_run(self):
        case = self.open()
        with mock.patch.object(worker, "wait_for_daily_run", side_effect=cases.Wait("busy", 10)):
            worker.run(cases.claim(worker.HANDLERS))
        self.assertEqual((self.gem.asked, self.said), ([], []))
        self.work()
        self.assertEqual(self.state(case), "reading")

    def test_wrong_document_fails_at_once(self):
        self.gem.pages[f"{B}/showbidDocument/{self.id}"] = make_pdf(["Bid Number : GEM/2026/B/5 " + WORDS])
        case = self.open()
        self.work()
        self.assertIn("is not " + self.no, self.said[0][0])
        self.assertEqual(self.said[0][1][0][1], f"c:collect:{case['id']}")
        self.assertEqual(len(self.said), 1)

    def test_tender_without_a_document(self):
        case = cases.go_ahead({"bid_ref": f"iitism:N-{self.id}", "title": "T", "doc_url": None})[0]
        self.work()
        self.assertIn("No document has been published", chat.card(case["id"])[0])
        self.assertEqual(self.gem.asked, [])
        self.assertEqual(self.rows(case), {})

    # ── the queue ──
    def test_job_of_a_dead_worker_runs_again_but_not_for_ever(self):
        case = self.open()
        job = cases.claim(worker.HANDLERS)
        self.assertIsNone(cases.claim(worker.HANDLERS))
        for _ in range(3):
            cases.release_jobs()
            job = cases.claim(worker.HANDLERS)
        worker.run(job)
        self.assertIn("cut off every time", self.said[0][0])
        self.assertEqual(store._req("GET", "pipeline_jobs", params={"id": f"eq.{job['id']}"})[0]["status"], "failed")
        self.assertEqual(self.state(case), "collecting")

    def test_expired_lease_is_taken_over(self):
        self.open()
        job = cases.claim(worker.HANDLERS)
        store._req("PATCH", "pipeline_jobs", params={"id": f"eq.{job['id']}"}, body={"lease_until": "2020-01-01T00:00:00Z"})
        self.assertEqual(cases.claim(worker.HANDLERS)["id"], job["id"])

    def test_daily_recheck_is_queued_once(self):
        case = self.open()
        self.work()
        store._req("PATCH", "pipeline_jobs", params={"status": "eq.queued"}, body={"status": "cancelled"})
        with mock.patch.object(worker, "RECHECK_HOUR", 0):
            worker.recheck_open_cases()
            n = len(store._req("GET", "pipeline_jobs", params={"status": "eq.queued"}))
            worker.recheck_open_cases()
        jobs = store._req("GET", "pipeline_jobs", params={"status": "eq.queued"})
        self.assertEqual(len(jobs), n)
        self.assertIn(case["id"], [j["case_id"] for j in jobs])

    def test_id_learnt_later_fetches_the_corrigendum(self):
        case = self.open(gem_id=None, doc_url=None)
        self.work()
        self.assertIn("No GeM link", casecard.details(casecard.look(case["id"])))
        self.open()
        self.work()
        self.assertIn(f"{B}/bidding/bid/viewCorrigendum/{self.id}", self.gem.asked)
        self.assertIn("Bid document", self.rows(case))

    def test_old_button_on_a_closed_case(self):
        case = self.open()
        cases.move(case["id"], ("collecting",), "dropped")
        self.assertIn("closed", bot.case_action("collect", case["id"])[0])


if __name__ == "__main__":
    unittest.main()
