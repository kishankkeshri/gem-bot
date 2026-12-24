"""Cases, Go ahead, /tracker and /case. Run with tests/run.sh: it starts a throwaway Supabase database and API.
"""
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import offline  # noqa: F401 - first: points everything at the throwaway services
import bot  # noqa: E402
from offline import chat  # noqa: E402
from gembot import cards, cases, store  # noqa: E402

GEM_TEXT = ("Bid Details /Bid End Date/Time 30-12-2026 12:00:00 /Organisation Name Test Institute /Office Name X "
            "/Item Category Test Printing /Document required from seller PAN Bid Number : {no} Dated : 01-12-2026 {more}")


def draft(ref, **kw):
    return dict({"bid_ref": ref, "title": "Test", "end_at": "2026-12-30T12:00:00+05:30"}, **kw)


def rows(table, **eq):
    return store._req("GET", table, params=dict({k: f"eq.{v}" for k, v in eq.items()}, select="*", order="id"))


class GoAhead(unittest.TestCase):
    def test_new_then_repeated(self):
        case, how = cases.go_ahead(draft("GEM/2026/B/100"))
        self.assertEqual((how, case["state"]), ("new", "collecting"))
        again, how = cases.go_ahead(draft("GEM/2026/B/100"))
        self.assertEqual((how, again["id"]), ("open", case["id"]))
        self.assertEqual(len(rows("pipeline_jobs", case_id=case["id"])), 1)
        self.assertEqual(len(rows("bid_case_events", case_id=case["id"])), 1)

    def test_taps_at_the_same_moment(self):
        out, gate = [], threading.Barrier(6)

        def tap():
            gate.wait()
            out.append(cases.go_ahead(draft("GEM/2026/B/101")))
        threads = [threading.Thread(target=tap) for _ in range(6)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sorted(how for _, how in out), ["new"] + ["open"] * 5)
        self.assertEqual(len({c["id"] for c, _ in out}), 1)
        self.assertEqual(len(rows("pipeline_jobs", case_id=out[0][0]["id"])), 1)

    def test_dropped_case_reopens_and_filed_stays(self):
        case, _ = cases.go_ahead(draft("GEM/2026/B/102"))
        store._req("PATCH", "pipeline_jobs", params={"case_id": f"eq.{case['id']}"}, body={"status": "done"})
        self.assertTrue(cases.move(case["id"], ("collecting",), "dropped", drop_reason="price"))
        self.assertFalse(cases.move(case["id"], ("collecting",), "reading"))  # it has moved on
        case, how = cases.go_ahead(draft("GEM/2026/B/102"))
        self.assertEqual((how, case["state"], case["drop_reason"]), ("reopened", "collecting", None))
        self.assertEqual([j["status"] for j in rows("pipeline_jobs", case_id=case["id"])], ["done", "queued"])
        cases.move(case["id"], ("collecting",), "filed", filed_at="2026-12-29T10:00:00+05:30")
        self.assertEqual(cases.go_ahead(draft("GEM/2026/B/102"))[1], "open")
        self.assertEqual(cases.find("bid_ref", "GEM/2026/B/102")["state"], "filed")

    def test_cut_off_between_case_and_job_is_repaired(self):
        with mock.patch.object(cases, "enqueue", side_effect=RuntimeError("down")), self.assertRaises(RuntimeError):
            cases.go_ahead(draft("GEM/2026/B/103"))
        case, how = cases.go_ahead(draft("GEM/2026/B/103"))
        self.assertEqual(how, "open")
        self.assertEqual(len(rows("pipeline_jobs", case_id=case["id"])), 1)

    def test_missing_id_is_filled_but_never_replaced(self):
        cases.go_ahead(draft("GEM/2026/B/104"))
        self.assertEqual(cases.go_ahead(draft("GEM/2026/B/104", gem_id=55))[0]["gem_id"], 55)
        self.assertEqual(cases.go_ahead(draft("GEM/2026/B/104", gem_id=66))[0]["gem_id"], 55)


class FromCard(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        (self.data / "text").mkdir()

    def card(self, text, key="iitism:WS-1", **kw):
        (self.data / "text" / "doc.txt").write_text(text)
        return dict({"key": key, "title": "T", "org": "IIT", "end": "2026-12-30", "pdf": "/elsewhere/doc.pdf",
                     "doc_url": "https://x/doc.pdf"}, **kw)

    def one(self, sid, text, **kw):
        return {sid: self.card(text, **kw)}

    def test_iit_card_takes_the_id_from_its_gem_twin(self):
        cards_ = self.one("s", GEM_TEXT.format(no="GEM/2026/B/210", more=""))
        cards_[cases.state.short_id("gem:GEM/2026/B/210")] = {"doc_url": "https://bidplus.gem.gov.in/showbidDocument/88"}
        self.assertEqual(cases.from_card("s", cards_, self.data)["gem_id"], 88)

    def test_iit_and_gem_listing_of_one_bid_share_a_case(self):
        a = cases.from_card("s1", self.one("s1", GEM_TEXT.format(no="GEM/2026/B/200", more="earlier bid GEM/2026/B/9")), self.data)
        b = cases.from_card("s2", self.one("s2", "", key="gem:GEM/2026/B/200", doc_url="https://bidplus.gem.gov.in/showbidDocument/77"), self.data)
        self.assertEqual((a["bid_ref"], a["end_at"], a["gem_id"]), ("GEM/2026/B/200", "2026-12-30T12:00:00+05:30", None))
        self.assertEqual((b["bid_ref"], b["gem_id"], b["end_at"]), ("GEM/2026/B/200", 77, "2026-12-30T23:59:59+05:30"))
        self.assertEqual(cases.go_ahead(a)[1], "new")
        case, how = cases.go_ahead(b)
        self.assertEqual((how, case["gem_id"], case["card_sid"]), ("open", 77, "s1"))

    def test_unclear_number_keeps_the_tender_number(self):
        two = GEM_TEXT.format(no="GEM/2026/B/201", more="Bid Number: GEM/2026/B/202")
        self.assertEqual(cases.from_card("s", self.one("s", two), self.data)["bid_ref"], "iitism:WS-1")
        self.assertEqual(cases.from_card("s", self.one("s", "NIT", pdf=None, end=None), self.data)["end_at"], None)

    def test_card_links_to_its_supabase_row(self):
        store._req("POST", "bids", body={"source_id": "iitism", "external_id": "WS/1 (A)"}, prefer="return=minimal")
        d = cases.from_card("s", self.one("s", "NIT", key="iitism:WS/1 (A)"), self.data)
        self.assertEqual(cases.go_ahead(d)[0]["bid_id"], rows("bids", external_id="WS/1 (A)")[0]["id"])


class Chat(unittest.TestCase):
    def setUp(self):
        self.sent, self.acks = [], []
        chat.clear()
        for target, new in ((bot, {"tg": lambda t, method, **kw: self.sent.append(dict(kw, method=method)) or {},
                                   "_ack": lambda q, text: self.acks.append(text)}),):
            for name, fn in new.items():
                p = mock.patch.object(target, name, fn)
                p.start()
                self.addCleanup(p.stop)
        self.card = {"key": "gem:GEM/2026/B/300", "title": "Fan <b> & co", "org": "X", "end": "2026-12-30",
                     "doc_url": "https://bidplus.gem.gov.in/showbidDocument/300", "status": "watch"}
        p = mock.patch.object(bot.state, "load", lambda: {"bids": {"abc": self.card}})
        p.start()
        self.addCleanup(p.stop)

    def settle(self):
        bot.CASE_WORKERS.submit(lambda: None).result(timeout=20)
        return [m["text"] for m in self.sent]

    def test_button_only_on_watched_cards_when_on(self):
        self.assertNotIn("Go ahead", cards.keyboard("abc"))
        self.assertNotIn("Go ahead", cards.keyboard("abc", "skip"))
        self.assertEqual(json.loads(cards.keyboard("abc", "watch"))["inline_keyboard"][1][0]["callback_data"], "g:abc")
        self.assertIn("Go ahead", cards.keyboard("abc", "new", ready=True))  # no OEM letter, no EMD: no Watch tap needed
        self.assertNotIn("Go ahead", cards.keyboard("abc", "skip", ready=True))
        facts = {"oem_auth_required": None}
        bid = {"best": {"rating": "AMBER", "emd": {"money_in": False}}, "f": lambda k: facts.get(k)}
        self.assertTrue(cards.easy(bid))
        for change in ({"oem_auth_required": "Yes"},):
            facts.update(change)
            self.assertFalse(cards.easy(bid))
        facts["oem_auth_required"] = None
        self.assertFalse(cards.easy(dict(bid, best={"rating": "AMBER", "emd": {"money_in": True}})))
        self.assertFalse(cards.easy(dict(bid, best={"rating": "RED", "emd": {"money_in": False}})))
        self.assertFalse(cards.easy(dict(bid, best={"rating": "AMBER"})))  # EMD not worked out: not easy
        with mock.patch.dict(os.environ, PIPELINE="off"):
            self.assertNotIn("Go ahead", cards.keyboard("abc", "watch"))
            bot.on_button({"id": "1", "data": "g:abc"})
            bot.on_message({"text": "/tracker"})
        self.assertEqual((self.settle(), self.acks), ([], ["The bid pipeline is switched off"]))

    def test_go_ahead_tap_then_tracker_and_case(self):
        for _ in range(2):
            bot.on_button({"id": "1", "data": "g:abc", "message": {"message_id": 5}})
        first, second = self.settle()
        self.assertIn("Case opened", first)
        self.assertIn("Fan &lt;b&gt; &amp; co", first)
        self.assertIn("already has a case", second)
        self.assertEqual(self.sent[0]["reply_to_message_id"], 5)
        n = cases.find("bid_ref", "GEM/2026/B/300")["id"]
        self.sent.clear()
        for text in ("/tracker", f"/case_{n}", f"/case {n}", "/case gem/2026/b/300",
                     "/case https://bidplus.gem.gov.in/showbidDocument/300", "/case", "/case 999999", "/case GEM/2026/B/999"):
            bot.on_message({"text": text})
        out = self.settle()
        self.assertIn("GEM/2026/B/300", out[0])  # the tracker; each /case brings the card in again
        self.assertEqual(sum(m.get("reply_to_message_id") is None and "GEM/2026/B/300" in m["text"] for m in chat.messages.values()), 4)
        self.assertIn("Send /case with", out[1])
        self.assertIn("No case for 999999", out[2])
        self.assertIn("No case for GEM/2026/B/999", out[3])

    def test_supabase_down_is_said_and_nothing_is_lost(self):
        with mock.patch.object(store, "_req", side_effect=store.requests.ConnectionError("secret-url")):
            bot.on_button({"id": "1", "data": "g:abc"})
            text = self.settle()[0]
        self.assertIn("try again", text)
        self.assertNotIn("secret-url", text)

    def test_link_without_a_card(self):
        page = mock.Mock(content=b"%PDF-1.4")
        with mock.patch.object(cases.PoliteSession, "get", return_value=page):
            with mock.patch.object(cases.pdf, "page_texts", return_value=[GEM_TEXT.format(no="GEM/2026/B/400", more="")]):
                bot.on_message({"text": "/case https://bidplus.gem.gov.in/showbidDocument/400"})
                self.assertIn("Case opened", self.settle()[-1])
            with mock.patch.object(cases.pdf, "page_texts", return_value=["Bid Number: GEM/2026/R/401"]):
                bot.on_message({"text": "/case https://bidplus.gem.gov.in/showbidDocument/401"})
                self.assertIn("no GeM bid number", self.settle()[-1])
            page.content = b"<html>bot check</html>"
            bot.on_message({"text": "/case https://bidplus.gem.gov.in/showbidDocument/402"})
            self.assertIn("did not return a bid document", self.settle()[-1])
        self.assertEqual(cases.find("bid_ref", "GEM/2026/B/400")["gem_id"], 400)

    def test_long_tracker_is_split(self):
        row = {"id": 1, "title": "<" * 200, "bid_ref": "GEM/2026/B/1", "state": "reading", "days_left": 2,
               "files_missing": 1, "next_action": "x"}
        msgs = cards.tracker_messages([dict(row, id=i) for i in range(60)])
        self.assertGreater(len(msgs), 1)
        self.assertTrue(all(len(m) <= 4096 for m in msgs))
        self.assertEqual(sum(m.count("/case_") for m in msgs), 60)
        for days, words in ((None, "not known"), (-2, "closed 2"), (0, "TODAY"), (1, "in 1 day")):
            self.assertIn(words, "\n".join(cards.case_lines(dict(row, days_left=days))))


if __name__ == "__main__":
    unittest.main()
