"""The deep read: quote checks, the decision, the token cap and what the owner is told. Gemini is faked."""
import copy
import json
import os
import unittest
from unittest import mock

import offline  # noqa: F401 - first
import requests

import bot
import worker
from gembot import casecard, cases, deep_read, files, gemini, store

FIRM = {"id": "A", "name": "Test Firm", "mse": True, "udyam_nic_editable": True, "udyam_activity": "manufacturing", "no_upfront_money": True,
        "avg_turnover_3y_inr": 0, "past_govt_orders": [], "oem_authorisations": [], "licences": [], "own_brands": [], "nic_codes": [],
        "fits": ["goods_supply", "installation", "services"]}
BID = ("Bid Details /Bid End Date/Time 30-12-2026 12:00:00 /Bid Opening /Organisation Name X /Office Name Y /Item Category Printing Service "
       "/MSE Relaxation for Years Of Experience and Turnover No /Document required from seller PAN Bid Number : {no} "
       "/EMD Detail /Required No /Bid to RA enabled No")
ANSWER = {"summary": "Printing of banners.", "facts": [], "requirements": [], "submit": [], "conflicts": []}


def cite(quote, file=1, page=1, **kw):
    return dict(kw, file=file, page=page, quote=quote)


class Reply:
    def __init__(self, status, body):
        self.status_code, self.ok, self._body = status, status < 400, body

    def json(self):
        return self._body


class DeepRead(unittest.TestCase):
    n = 5000

    def setUp(self):
        DeepRead.n += 1
        self.no = f"GEM/2026/B/{DeepRead.n}"
        self.case = cases.go_ahead({"bid_ref": self.no, "title": "Printing", "end_at": "2026-12-30T12:00:00+05:30"})[0]
        self.id = self.case["id"]
        store._req("PATCH", "pipeline_jobs", params={"status": "in.(queued,running)"}, body={"status": "cancelled"})
        cases.move(self.id, ("collecting",), "reading")
        self.said, self.sent, self.asked, self.answer = [], [], [], copy.deepcopy(ANSWER)
        self.docs = {"Bid document": ("bid", [BID.format(no=self.no)])}
        self.status = 200
        for target, name, new in ((worker, "say", lambda t, b=None, reply_to=None: self.said.append((t, b))),
                                  (gemini.requests, "post", self.gemini), (files, "load", lambda cid, f: self.saved(f["name"])),
                                  (deep_read.yaml, "safe_load", lambda s: {"entities": [FIRM]})):
            p = mock.patch.object(target, name, new)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(deep_read.cases, "ROOT", mock.MagicMock())
        p.start()
        self.addCleanup(p.stop)

    def report(self):
        """The card and its details, as the owner sees them."""
        s = casecard.look(self.id)
        return casecard.card(s)[0] + "\n" + casecard.details(s)

    def saved(self, name):
        return dict({"scanned": [], "unread": []}, pages=self.docs[name][1])

    def gemini(self, url, headers, json, timeout):
        self.asked.append((url, json))
        if url.endswith("countTokens"):
            return Reply(200, {"totalTokens": 1000})
        if self.status != 200:
            return Reply(self.status, {"error": {"message": "no"}})
        return Reply(200, {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "x", "thought": True}, {"text": self.text()}]}}],
                           "usageMetadata": {"totalTokenCount": 1234}})

    def text(self):
        return json.dumps(self.answer)

    def go(self):
        for name, (kind, _) in self.docs.items():
            cases.record_file(self.id, kind, name, sha256="0" * 64, path="x", status="read")
        cases.enqueue(self.id, "read")
        store._req("PATCH", "pipeline_jobs", params={"status": "eq.queued"}, body={"run_after": "2020-01-01T00:00:00Z"})
        worker.run(cases.claim(("read",)))
        return cases.find("id", self.id)

    # ── quotes ──
    def test_quote_check(self):
        docs = [{"name": "A", "pages": ["The EMD is Rs. 5,000 only.", "Bidder must submit", "the PAN card copy."]}]
        self.assertEqual([(e["page"], e["ok"]) for e in (
            deep_read.check(cite("EMD is Rs 50000 only"), docs),
            deep_read.check(cite("emd is rs. 5,000 ONLY"), docs),
            deep_read.check(cite("The EMD is Rs. 5,000", page=3), docs),  # right words, wrong page
            deep_read.check(cite("must submit the PAN card", page=2), docs),  # runs over the page break
            deep_read.check(cite("EMD"), docs), deep_read.check(cite("The EMD is", file=9), docs))],
            [(1, False), (1, True), (1, True), (2, True), (1, False), (1, False)])

    def test_quote_check_forgives_spacing_but_not_numbers(self):
        docs = [{"name": "A", "pages": ["turno ver should be at least Rs. 1.3 4 Lakhs for a ny bidder"]}]
        for quote, ok in (("turnover should be at least Rs. 1.34 Lakhs", True), ("at least Rs. 13.4 Lakhs", False),
                          ("at least Rs. 134 Lakhs", False), ("at least Rs 1.34 Lakhs for any bidder", True)):
            self.assertEqual(deep_read.check(cite(quote), docs)["ok"], ok, quote)

    # ── decisions ──
    def test_clean_bid_goes_on_to_documents(self):
        self.answer["submit"] = [cite("Document required from seller PAN", name="PAN card", signed_by="issued certificate", format_given=False)]
        self.assertEqual(self.go()["state"], "preparing")
        self.assertIn("No blocker found", self.report())
        self.assertIn("PAN card", self.report())
        self.assertNotIn("Only you can tell", self.report())
        self.assertIn('page 1: "Document required from seller PAN"', deep_read.as_text(cases.find("id", self.id), cases.last_read(self.id)))
        self.assertEqual(gemini.used_this_month() > 0, True)

    def test_turnover_blocks_and_can_be_overridden(self):
        self.docs["ATC"] = ("atc", ["Average annual turnover of the bidder must be at least Rs 900000 in three years."])
        self.answer["facts"] = [cite("turnover of the bidder must be at least Rs 900000", file=2, field="turnover_min", value="900000")]
        case = self.go()
        self.assertEqual(case["state"], "blocked")
        self.assertEqual((case["blocker"]["items"][0]["doc"], case["blocker"]["items"][0]["page"]), ("ATC", 1))
        self.assertIn("must be at least Rs 900000", self.report())
        self.assertIn("despite", bot.case_action("go", self.id)[0])
        self.assertIn("out of date", bot.case_action("go", self.id)[0])  # tapped twice
        self.assertEqual(cases.find("id", self.id)["state"], "preparing")
        cases.move(self.id, ("preparing",), "reading")  # read again after a corrigendum: the same blocker stays accepted
        self.assertEqual(self.go()["state"], "preparing")
        self.assertIn("Going on despite", self.report())
        self.docs["ATC"][1][0] += " Supply of diesel needs a licence."
        self.answer["requirements"] = [cite("Supply of diesel needs a licence", file=2, topic="licence", text="A diesel licence.", mandatory=True)]
        cases.move(self.id, ("preparing",), "reading")
        self.assertEqual(self.go()["state"], "blocked")  # a new one asks again

    def test_invented_fact_never_decides(self):
        self.answer["facts"] = [cite("annual turnover of at least 50 crore", field="turnover_min", value="500000000")]
        self.assertEqual(self.go()["state"], "preparing")
        self.assertIn("could not confirm", self.report())

    def test_experience_stated_only_in_the_buyers_terms(self):
        self.docs["ATC"] = ("atc", ["Bidder must have executed similar works in the last seven years."])
        need = dict(topic="experience", text="Similar work in 7 years.", mandatory=True)
        self.answer["requirements"] = [cite("executed similar works in the last seven years", file=2, **need)]
        case = self.go()
        self.assertEqual((case["state"], case["blocker"]["items"][0]["doc"]), ("blocked", "ATC"))
        docs = [dict(self.saved(n), name=n, kind=k, original=None) for n, (k, _) in self.docs.items()]
        read_ = {"facts": [], "requirements": [dict(need, doc="ATC", page=1, quote="q", ok=True)]}

        def blocked(text=None, **entity):
            d = copy.deepcopy(docs)
            d[0]["pages"] = [text or d[0]["pages"][0]]
            return bool(deep_read.decide(case, d, read_, dict(FIRM, **entity))["blockers"])
        self.assertTrue(blocked())
        self.assertFalse(blocked(past_govt_orders=[{"value_inr": 1}]))
        relax = docs[0]["pages"][0].replace("Turnover No", "Turnover Yes")
        self.assertFalse(blocked(relax))
        self.assertTrue(blocked(relax, mse=False))
        read_["requirements"][0]["ok"] = False  # an unconfirmed quote is shown, but does not decide
        self.assertFalse(blocked())

    def test_contract_wording_is_no_blocker_but_a_demand_is(self):
        land = "The owner may make available land for construction of contractor s field office."
        bond = "An insurance surety bond shall be from a company approved by IRDAI."
        need = "The bidder shall hold a valid drug licence for wholesale."
        docs = [dict(name="Bid document", kind="bid", pages=[BID.format(no=self.no)]), dict(name="ATC", kind="atc", pages=[land, bond + " " + need])]
        read_ = {"facts": [], "requirements": []}
        self.assertEqual(deep_read.decide(self.case, docs, read_, FIRM)["blockers"], [])
        read_["requirements"] = [deep_read.check(cite(need, file=2, page=2, topic="licence", mandatory=True, text="A drug licence is needed."), docs)]
        got = deep_read.decide(self.case, docs, read_, FIRM)["blockers"]
        self.assertEqual([(b["doc"], b["page"], b["quote"]) for b in got], [("ATC", 2, need)])
        read_["requirements"][0]["ok"] = False
        self.assertEqual(deep_read.decide(self.case, docs, read_, FIRM)["blockers"], [])

    def test_demands_on_the_firm_are_in_the_message(self):
        self.answer["requirements"] = [cite("PAN", topic=t, text=x, mandatory=m) for t, x, m in (
            ("eligibility", "Must be a registered company.", True), ("location", "Office in Bihar.", True),
            ("licence", "ISO is welcome.", False), ("payment", "Paid in 45 days.", True))]
        self.go()
        text = self.report().split("Only you can tell")[1].split("To submit")[0]
        self.assertTrue("registered company" in text and "Bihar" in text)
        self.assertFalse("ISO" in text or "45 days" in text)

    def test_buyers_answer_beats_the_brand_in_the_bid(self):
        self.docs["Bid document"] = ("bid", [BID.format(no=self.no) + " Make SEGI Model P6 /"])
        self.assertIn("SEGI", self.decided())
        self.answer["requirements"] = [cite("EMD Detail /Required No", topic="oem_authorisation", text="Any OEM's letter will do.", mandatory=True)]
        self.assertEqual(self.decided(), "Any OEM's letter will do.")

    def decided(self):
        docs = [dict(self.saved(n), name=n, kind=k, original=None) for n, (k, _) in self.docs.items()]
        read_ = {k: [deep_read.check(e, docs) for e in self.answer[k]] for k in ("facts", "requirements")}
        return deep_read.decide(self.case, docs, read_, FIRM)["oem"]

    def test_oem_letter(self):
        self.answer["requirements"] = [cite("EMD Detail /Required No", topic="oem_authorisation", text="A dealer needs the OEM's letter.", mandatory=True)]
        self.assertEqual(self.go()["state"], "needs_oem")
        self.assertIn("OEM's letter", self.report().replace("&#x27;", "'"))

    def test_corrigendum_beats_the_bid(self):
        self.docs = {"Corrigendum": ("corrigendum", ["EMD of Rs 5000 is now required from all bidders including MSE."]), **self.docs}
        self.answer["facts"] = [cite("EMD of Rs 5000 is now required", field="emd", value="5000")]
        docs, _ = [dict(self.saved(n), name=n, kind=k, original=None) for n, (k, _) in self.docs.items()], None
        facts = deep_read._facts(self.case, docs, [deep_read.check(f, docs) for f in self.answer["facts"]], [])
        self.assertEqual(facts["emd"]["value"], "5000")
        self.assertNotIn("end_date", facts)

    def test_drop_and_reading_a_dropped_case(self):
        self.assertIn("dropped", bot.case_action("drop", self.id)[0])
        self.assertEqual(self.go()["state"], "dropped")
        self.assertEqual((self.said, self.asked), ([], []))

    # ── Gemini misbehaving ──
    def job(self):
        return store._req("GET", "pipeline_jobs", params={"case_id": f"eq.{self.id}", "kind": "eq.read", "order": "id.desc"})[0]

    def test_quota_waits_and_says_so_once(self):
        self.status = 429
        self.go()
        store._req("PATCH", "pipeline_jobs", params={"id": f"eq.{self.job()['id']}"}, body={"run_after": "2020-01-01T00:00:00Z"})
        worker.run(cases.claim(worker.HANDLERS))
        self.assertEqual((self.job()["status"], self.job()["attempts"], len(self.said)), ("queued", 0, 1))
        self.assertIn("billing", self.said[0][0])

    def test_cap_stops_before_spending(self):
        with mock.patch.dict(os.environ, GEMINI_MONTHLY_TOKENS="10"):
            self.go()
        self.assertIn("limit is reached", self.said[0][0])
        self.assertTrue(all(u.endswith("countTokens") for u, _ in self.asked))

    def test_bad_json_is_counted_retried_and_then_offered(self):
        before = gemini.used_this_month()
        with mock.patch.object(self, "text", lambda: "{cut"):
            self.go()
            for _ in range(2):
                store._req("PATCH", "pipeline_jobs", params={"id": f"eq.{self.job()['id']}"}, body={"run_after": "2020-01-01T00:00:00Z"})
                worker.run(cases.claim(worker.HANDLERS))
        self.assertEqual(gemini.used_this_month() - before, 3 * 1234)
        self.assertEqual(self.job()["status"], "failed")
        self.assertEqual(self.said[0][1][0][1], f"c:read:{self.id}")
        self.assertIn("again", bot.case_action("read", self.id)[0])

    def test_gemini_unreachable_waits_quietly(self):
        with mock.patch.object(gemini.requests, "post", side_effect=requests.ConnectionError("key-in-url")):
            self.go()
        self.assertEqual((self.job()["status"], self.said), ("queued", []))
        self.assertNotIn("key-in-url", self.job()["error"])

    def test_firm_details_are_never_sent(self):
        self.go()
        sent = json.dumps([b for _, b in self.asked])
        self.assertNotIn(FIRM["name"], sent)

    def test_message_stays_within_telegrams_limit(self):
        many = [cite("nowhere to be found", text="<&>" * 60, topic="other", mandatory=True) for _ in range(80)]
        self.answer.update(requirements=many, conflicts=[cite("x", text="<&>" * 60)] * 20, summary="<&>" * 300,
                           submit=[cite("x", name="<&>" * 60, signed_by="oem", format_given=True)] * 60)
        self.go()
        s = casecard.look(self.id)
        self.assertLessEqual(max(len(casecard.card(s)[0]), len(casecard.details(s))), 4096)


if __name__ == "__main__":
    unittest.main()
