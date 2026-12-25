"""Filling the buyer's forms: our words go on top of an unchanged page, and nothing is signed without a tap. Gemini is faked."""
import copy
import io
import json
import re
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import offline  # noqa: F401 - first
from offline import chat
import pdfplumber
from PIL import Image
from pypdf import PdfReader
from reportlab.pdfgen.canvas import Canvas

import bot
import worker
from gembot import casecard, cases, deep_read, files, forms, oem, store

US = {"id": "A", "name": "Test Firm", "signatory": "A Person", "signatory_title": "Proprietor"}
DETAILS = {"pan": "ABCDE1234F", "gstin": "20ABCDE1234F1Z5", "udyam": "UDYAM-JH-00-1", "phone": "9000000001", "email": "us@firm.in", "bank_holder": "Test Firm",
           "bank_name": "Some Bank", "bank_branch": "Main", "bank_account": "998877665544", "bank_account_type": "Current", "bank_ifsc": "SBIN0000001",
           "bank_micr": "826000001", "address": "2nd Floor, Some House, Some Road, Dhanbad - 826001", "address_short": "Some Road, Dhanbad - 826001",
           "place": "Dhanbad", "state": "Jharkhand", "pin": "826001", "papers": [{"name": "PAN card.pdf", "file": "pan.pdf", "when": r"\bPAN\b"},
                                                                               {"name": "Cheque.pdf", "file": "pan.pdf", "when": "cheque"}]}
READ = {"oem": "", "next": "preparing", "facts": [], "requirements": [], "summary": "", "blockers": [], "submit": [
    {"name": "Annexure-I: Declaration", "signed_by": "bidder"}, {"name": "Annexure-II: Undertaking", "signed_by": "bidder"},
    {"name": "PAN card", "signed_by": "issued certificate"}, {"name": "OEM catalogue", "signed_by": "oem"}, {"name": "Escalation matrix", "signed_by": "bidder"}]}
KINDS = {"M/s": "firm_name", "Bid No.": "bid_number", "Local content": "ask", "Amount": "ask", "Date:": "today", "Signature:": "signature", "Stamp:": "stamp"}


def buyers_form():
    """Two annexures and a page of plain text."""
    out = io.BytesIO()
    c = Canvas(out, pagesize=(595, 842))
    c.setFont("Helvetica", 11)
    for y, text in ((780, "ANNEXURE I"), (740, "We, M/s ____________________________ have read Bid No. ........................... in full"),
                    (710, "I am a Class-I supplier / Class-II supplier (strike out whichever does not apply)"),
                    (680, "Local content is ______________ %"), (650, "Amount ______________________"), (560, "Date:"), (530, "Signature:"), (500, "Stamp:")):
        c.drawString(70, y, text)
    c.showPage()
    c.setFont("Helvetica", 11)
    c.drawString(70, 780, "ANNEXURE II on the bidder's letter head")
    c.drawString(70, 740, "We, M/s ____________________________ are an Indian firm")
    c.grid([70, 200, 500], [600, 630, 660])
    c.drawString(75, 640, "Name")
    c.drawString(75, 610, "Phone")
    c.showPage()
    c.drawString(70, 780, "Terms of payment: thirty days after delivery.")
    c.showPage()
    c.save()
    return out.getvalue()


def text_of(data):
    return " ".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(data)).pages)


def pictures(data):
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        return sum(len(p.images) for p in pdf.pages)


def buyers_letters(data):
    """Everything on the pages that is not in our blue."""
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        return [[(c["text"], round(c["x0"], 1), round(c["top"], 1)) for c in p.chars if tuple(c["non_stroking_color"] or ()) != forms.BLUE] for p in pdf.pages]


class Forms(unittest.TestCase):
    ref = 900_000

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir, self.said, self.asked = Path(tmp.name), [], []
        firm = self.dir / "firm"
        firm.mkdir()
        for name in (*forms.MARKS.values(), "letterhead-header.png", "letterhead-footer.png"):
            Image.new("RGBA", (400, 60), (40, 20, 90, 255)).save(firm / name)
        (firm / "pan.pdf").write_bytes(buyers_form())
        for target, name, new in ((files, "CASES", self.dir / "cases"), (forms, "FIRM", firm), (forms, "details", lambda: DETAILS), (oem, "firm", lambda: US),
                                  (forms.gemini, "ask", self.gemini), (worker, "say", lambda text, buttons=None, reply_to=None: self.said.append((text, buttons)))):
            p = mock.patch.object(target, name, new)
            p.start()
            self.addCleanup(p.stop)
        store._req("PATCH", "pipeline_jobs", params={"status": "in.(queued,running)"}, body={"status": "cancelled"})
        Forms.ref += 1
        self.ref = f"GEM/2026/B/{Forms.ref}"
        chat.clear()
        self.id = cases.go_ahead({"bid_ref": self.ref, "title": "Lab tester", "org": "IIT", "end_at": "2027-06-30T12:00:00+05:30"})[0]["id"]
        cases.log(self.id, "read", **copy.deepcopy(READ))
        cases.move(self.id, ("collecting",), "preparing")
        self.keep("atc", "Terms", buyers_form())

    # ── helpers ──
    def keep(self, kind, name, data):
        files.CASES.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=files.CASES) as tmp:
            (Path(tmp) / "f").write_bytes(data)
            files.keep(self.id, kind, name, Path(tmp) / "f")

    def gemini(self, case_id, model, parts, schema, what):
        """Reads the numbered blanks as the real one would."""
        text = parts[0]["text"]
        self.asked.append(text)
        fills = []
        for line in text[text.index("===== PAGE"):].splitlines():
            for n in re.findall(r"\[\[(\d+)\]\]", line):
                before = line[:line.index(f"[[{n}]]")]
                near = max(KINDS, key=before.rfind)
                field = {"Name": "signatory", "Phone": "phone"}.get(before.split("|")[0].replace("TABLE ROW:", "").strip()) or KINDS[near]
                fills.append({"blank": int(n), "field": field, "question": {"Local content": "How much is local?", "Amount": "Which amount?"}.get(near, "")})
        return {"answer": {"forms": [{"title": "Annexure-I: Declaration", "pages": [1], "on_letterhead": False},
                                     {"title": "Annexure-II Undertaking", "pages": [2, 99], "on_letterhead": True}],
                           "fills": fills + [{"blank": 999, "field": "pan", "question": ""}],
                           "choices": [{"page": 1, "question": "Which class?", "options": ["Class-I supplier", "Class-II supplier"]},
                                       {"page": 1, "question": "Invented?", "options": ["Not there", "Nor this"]}]}}

    def work(self):
        self.said.clear()
        cases.enqueue(self.id, "forms")
        self.run_jobs()

    def run_jobs(self):
        while job := cases.claim(("forms",)):
            worker.run(job)

    def made(self, kind):
        return {f["name"]: (files.CASES / str(self.id) / f["path"]).read_bytes() for f in sorted(cases.files(self.id), key=lambda f: f["name"]) if f["kind"] == kind}

    def questions(self):
        return bot.case_action("questions", self.id)[0][0]

    def details(self):
        return casecard.details(casecard.look(self.id))

    def sign_verb(self):
        """The sign button on the case's card, if there is one."""
        return next((t.split(":")[1] for t in chat.taps(self.id) if t.startswith("c:sign-")), None)

    def answer(self, text):
        tag = re.search(r"QA-(\d+) v(\w+)", self.questions())
        out = bot.answer_questions(int(tag.group(1)), tag.group(2), text)
        self.said.clear()
        self.run_jobs()
        return out

    def sign(self):
        """Tap the sign button on the card."""
        out = bot.case_action(self.sign_verb(), self.id)
        self.said.clear()
        self.run_jobs()
        return out

    # ── the page ──
    def test_the_buyers_page_is_not_changed(self):
        self.work()
        self.answer("1: b\n2: 60")
        self.sign()
        before = buyers_letters(buyers_form())
        for kind in ("draft", "signed"):
            first, second = self.made(kind).values()
            self.assertEqual(buyers_letters(first), before[:1])
            self.assertEqual([c for c, _, _ in buyers_letters(second)[0]], [c for c, _, _ in before[1]])  # moved onto the letterhead, same words

    def test_details_stand_in_their_blanks_in_blue(self):
        self.work()
        first, second = self.made("draft").values()
        with pdfplumber.open(io.BytesIO(first)) as pdf:
            ours = [c for c in pdf.pages[0].chars if tuple(c["non_stroking_color"] or ()) == forms.BLUE]
        self.assertEqual("".join(c["text"] for c in sorted(ours, key=lambda c: c["x0"])).replace(" ", ""), f"M/sTestFirm{self.ref}")
        blanks = forms.blanks(files.CASES / str(self.id) / cases.files(self.id)[0]["path"])[0]["blanks"]
        for c in ours:
            self.assertTrue(any(b["x0"] - 1 <= c["x0"] and c["x1"] <= b["x1"] + 1 for b in blanks.values()), c["text"])
        self.assertIn("9000000001", text_of(second))
        self.assertIn("A Person", text_of(second))

    def test_gemini_sees_only_the_buyers_words_and_only_once(self):
        self.work()
        self.work()
        self.assertEqual(len(self.asked), 1)
        self.assertNotIn("thirty days", self.asked[0])  # a page without blanks
        for secret in (str(v) for k, v in DETAILS.items() if k not in ("papers", "place", "state", "bank_branch", "bank_account_type")):
            self.assertNotIn(secret, self.asked[0])
        self.assertNotIn("998877665544", json.dumps(cases.events(self.id, "forms")))

    def test_an_unsigned_form_has_no_date_signature_or_stamp(self):
        self.work()
        for data in self.made("draft").values():
            self.assertNotIn(f"{forms.today():%d/%m/%Y}", text_of(data))
        self.assertEqual([pictures(d) for d in self.made("draft").values()], [0, 2])  # the letterhead's two
        self.assertEqual(self.made("signed"), {})

    def test_long_words_stay_inside_small_blanks(self):
        out = io.BytesIO()
        c = Canvas(out)
        forms._write(c, 842, {"x0": 100, "x1": 168, "bottom": 300, "size": 11, "cell": None}, ["GEM/2026/B/8399999"])
        c.save()
        with pdfplumber.open(io.BytesIO(out.getvalue())) as pdf:
            self.assertLessEqual(max(x["x1"] for x in pdf.pages[0].chars), 168.5)

    def test_text_stays_inside_its_table_cell_or_is_refused(self):
        cell = {"x0": 103, "x1": 260, "bottom": 320, "size": 10.5, "cell": [100, 300, 263, 321]}
        for words in (["2nd Floor, Some House, Some Long Road, Some Quarter, Dhanbad, Jharkhand - 826001"], ["word " * 60, "short"]):
            out = io.BytesIO()
            c = Canvas(out, pagesize=(595, 842))
            forms._write(c, 842, cell, words)
            c.save()
            with pdfplumber.open(io.BytesIO(out.getvalue())) as pdf:
                chars = pdf.pages[0].chars
            self.assertTrue(chars and all(100 < x["x0"] and x["x1"] < 263 and x["top"] > 299 and x["bottom"] < 322 for x in chars))
        with self.assertRaises(ValueError):
            forms._write(c, 842, cell, ["word " * 60])

    def test_a_turned_page_is_left_to_the_owner(self):
        with mock.patch.object(forms, "draw", side_effect=ValueError("a turned page can't be filled")):
            self.work()
        self.assertEqual(self.made("draft"), {})
        self.assertIn("by hand", self.details())
        self.assertIsNone(self.sign_verb())

    # ── questions ──
    def test_money_is_never_asked_nor_filled(self):
        self.work()
        self.assertNotIn("Which amount", self.questions())
        self.assertIn("Amounts of money left empty", self.details())
        price = [n for n, f in forms.sheets(cases.find("id", self.id))[0]["plan"]["fills"].items() if f["field"] == "price"]
        self.assertEqual(len(price), 1)

    def test_answers_fill_the_blank_and_strike_out_the_rest(self):
        self.work()
        self.assertIsNone(self.sign_verb())  # no signing while something is open
        self.assertNotIn("Invented", self.questions())
        self.assertIn("a) Class-I supplier", self.questions())
        self.assertIn("1: answer with the letter", self.answer("1: z")[0])
        self.assertEqual(cases.find("id", self.id)["state"], "preparing")
        self.work()
        self.assertIn("2 answer(s)", self.answer("1: b\n2: 62.5")[0])
        self.assertEqual(cases.find("id", self.id)["state"], "ready")
        data = self.made("draft")["Annexure-I Declaration.pdf"]
        self.assertIn("62.5", text_of(data))
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            page = pdf.pages[0]
            [line] = [x for x in page.lines if tuple(x["stroking_color"]) == forms.BLUE]
            struck = "".join(c["text"] for c in page.chars if line["x0"] - 1 <= c["x0"] and c["x1"] <= line["x1"] + 1 and c["top"] < line["top"] < c["bottom"])
        self.assertEqual(struck, "Class-I supplier")

    def test_reading_the_owners_answers(self):
        q = [{"n": 1, "key": "k:1", "options": []}, {"n": 2, "key": "k:c0", "options": ["Class-I", "Class-II"]}]
        self.assertEqual(forms.parse_answers("1) 5 %\n2: class-ii", q, q), ({"k:1": "5 %", "k:c0": "Class-II"}, []))
        self.assertEqual(forms.parse_answers("Ranchi", q, q[:1]), ({"k:1": "Ranchi"}, []))
        self.assertEqual(forms.parse_answers("1: -", q, q), ({"k:1": ""}, []))
        for bad in ("Ranchi", "7: x", "1: धनबाद", "1: " + "x" * 201, "2: c"):
            said, wrong = forms.parse_answers(bad, q, q)
            self.assertEqual((said, len(wrong)), ({}, 1), bad)

    def test_no_questions_while_waiting_for_the_makers_letter(self):
        self.work()
        cases.move(self.id, ("preparing",), "needs_oem")
        todo = [t for t, _ in casecard.todo(casecard.look(self.id))]
        self.assertFalse([t for t in todo if "question" in t or "sign" in t], todo)
        self.assertTrue(self.made("draft"))  # filled all the same, ready for the day the letter comes

    def test_a_dash_leaves_the_blank_empty_and_counts_as_answered(self):
        self.work()
        self.answer("1: a\n2: -")
        self.assertIn("sign-", self.sign_verb())

    def test_answers_to_old_questions_are_refused(self):
        self.work()
        tag = re.search(r"QA-(\d+) v(\w+)", self.questions())
        self.keep("atc", "Terms", buyers_form().replace(b"%PDF-1.4", b"%PDF-1.5").replace(b"%PDF-1.3", b"%PDF-1.5"))
        with mock.patch.object(forms, "version", lambda *a: "other"):
            self.assertIn("have changed", bot.answer_questions(self.id, tag.group(2), "2: 5")[0])
        self.assertEqual(forms.answers(self.id), {})

    # ── signing ──
    def test_signed_copies_need_the_tap_and_carry_the_day(self):
        self.work()
        self.answer("1: b\n2: 60")
        unsigned = self.made("draft")
        with mock.patch.object(forms, "today", lambda: date(2026, 12, 24)):
            self.assertIn("Signing", self.sign()[0])
        self.assertEqual(self.made("draft"), unsigned)
        first, second = self.made("signed").values()
        self.assertIn("24/12/2026", text_of(first))
        self.assertEqual(pictures(first), 2)
        self.assertIn("24/12/2026", chat.pings[-1])

    def test_an_old_sign_button_does_nothing(self):
        self.work()
        self.answer("1: b\n2: 60")
        old = self.sign_verb()
        cases.log(self.id, "answers", said={forms.questions(forms.sheets(cases.find("id", self.id)))[1]["key"]: "70"})
        self.assertIn("have changed", bot.case_action(old, self.id)[0])
        cases.enqueue(self.id, "forms", sign=old.split("-")[1])  # tapped before, worked on after the change
        self.said.clear()
        self.run_jobs()
        self.assertIn("Nothing was signed", self.said[0][0])
        self.assertEqual(self.made("signed"), {})

    def test_a_new_answer_takes_the_signed_copies_out(self):
        self.work()
        self.answer("1: b\n2: 60")
        self.sign()
        self.assertEqual(len(self.made("signed")), 2)
        self.work()
        self.assertEqual(len(self.made("signed")), 2)  # nothing changed
        cases.log(self.id, "answers", said={forms.questions(forms.sheets(cases.find("id", self.id)))[1]["key"]: "70"})
        self.work()
        self.assertEqual(self.made("signed"), {})

    def test_a_closed_case_signs_nothing(self):
        self.work()
        self.answer("1: b\n2: 60")
        button = self.sign_verb()
        cases.move(self.id, ("ready",), "dropped")
        bot.case_action(button, self.id)
        self.run_jobs()
        self.assertEqual(self.made("signed"), {})

    # ── around it ──
    def test_the_report_lists_papers_and_what_is_left(self):
        self.work()
        text = self.details()
        self.assertEqual(list(self.made("paper")), ["PAN card.pdf"])
        self.assertIn("OEM catalogue (from the manufacturer)", text)
        self.assertIn("Escalation matrix (from you)", text)
        self.assertNotIn("Undertaking (from you)", text)

    def test_our_own_papers_are_not_read_as_the_buyers(self):
        self.work()
        docs, missing = deep_read.load_docs(self.id)
        self.assertEqual(([d["kind"] for d in docs], missing), (["atc"], []))
        self.assertEqual(len(forms.sheets(cases.find("id", self.id), ask=True)), 1)
        self.assertNotIn("PAN card", self.details().split("<b>The bid's files</b>")[1].split("\n\n")[0])

    def test_word_files_are_left_to_the_owner(self):
        with mock.patch.object(files, "sniff", lambda p: "docx"), mock.patch.object(files, "read", lambda p: {"pages": ["Annexure"], "scanned": [], "unread": []}):
            self.keep("atc", "Annexures", b"x")
        self.work()
        self.assertIn("Annexures: a Word file", self.details())


if __name__ == "__main__":
    unittest.main()
