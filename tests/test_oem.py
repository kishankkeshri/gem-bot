"""OEM requests: finding an address, the Send tap, test mode, crashes while sending, answers and reminders. Gmail is faked."""
import copy
import os
import re
import smtplib
import tempfile
import unittest
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from unittest import mock

import offline  # noqa: F401 - first
from offline import chat

import bot
import worker
from gembot import casecard, cases, files, mailer, oem, store
from test_worker import make_pdf

US = {"id": "A", "name": "Test Firm", "mse": True, "signatory": "A Person", "signatory_title": "Proprietor"}
READ = {"oem": "A dealer needs the manufacturer's letter.", "next": "needs_oem", "facts": [{"field": "key_specs", "value": "GSM 160"}],
        "requirements": [{"topic": "experience"}], "submit": [{"name": "BIS licence", "signed_by": "oem", "format_given": True}]}
WEB = {"https://mill.co.in": '<a href="/contact-us">Contact</a> hr@mill.co.in',
       "https://mill.co.in/contact-us": 'Write to <a href="mailto:Sales@Mill.co.in?subject=x">us</a>, hr@mill.co.in or agent@other.com',
       "https://nomail.in": "Call us"}


class Gmail:
    """SMTP and IMAP of one account."""

    def __init__(self):
        self.sent, self.inbox, self.trouble, self.login_ok = [], [], None, True

    def SMTP_SSL(self, *a, **kw):
        return self

    IMAP4_SSL = SMTP_SSL

    def login(self, user, password):
        if not self.login_ok:
            raise (smtplib.SMTPAuthenticationError(535, b"no") if self.side == "smtp" else mailer.imaplib.IMAP4.error("no"))

    side = "smtp"

    def send_message(self, m, sender, to):
        trouble, self.trouble = self.trouble, None
        if trouble and not (isinstance(trouble, tuple) and trouble[0] == "after"):
            raise trouble
        self.sent.append((to, m))
        if trouble:
            raise trouble[1]

    def close(self):
        pass

    logout = close

    def list(self):
        return "OK", [b'(\\HasNoChildren) "/" "INBOX"', b'(\\HasNoChildren \\Sent) "/" "[Gmail]/Gesendet"', b'(\\HasNoChildren \\Junk) "/" "[Gmail]/Spam"']

    def select(self, name, readonly):
        assert readonly
        self.box = {"INBOX": self.inbox, '"[Gmail]/Gesendet"': [m for _, m in self.sent]}.get(name, [])
        return "OK", [b"1"]

    def uid(self, what, *args):
        if what == "SEARCH":
            hits = [i for i, m in enumerate(self.box, 1) if args[0] == "SINCE" or f'"{m["Message-ID"]}"' == args[2]]
            return "OK", [" ".join(map(str, hits)).encode()]
        out = []
        for i in args[0].split(","):
            m = self.box[int(i) - 1]
            if "SIZE" in args[1]:
                out.append(f"1 (UID {i} RFC822.SIZE 100)".encode())
            else:
                body = m.as_bytes() if "BODY.PEEK[]" in args[1] else m.as_bytes().split(b"\n\n")[0] + b"\n\n"
                out += [(f"1 (UID {i} BODY[] {{9}}".encode(), body), b")"]
        return "OK", out


class Oem(unittest.TestCase):
    ref = 800_000

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.mail, self.said, self.web = Gmail(), [], dict(WEB)
        self.found = [{"name": "Mill <Ltd>", "website": "mill.co.in", "contact_page": "", "why": "Makes it."},
                      {"name": "No Mail", "website": "https://nomail.in", "contact_page": "", "why": "Makes it."}]
        self.ask = mock.Mock(side_effect=lambda *a, **k: {"answer": {"companies": self.found}})
        for target, name, new in (
                (files, "CASES", Path(tmp.name) / "cases"), (mailer.smtplib, "SMTP_SSL", self.mail.SMTP_SSL),
                (mailer.imaplib, "IMAP4_SSL", self.mail.SMTP_SSL), (oem.gemini, "ask", self.ask), (oem, "firm", lambda: US),
                (oem, "page", lambda url: (url, self.web[url]) if url in self.web else None),
                (worker, "say", lambda text, buttons=None, reply_to=None: self.said.append((text, buttons)))):
            p = mock.patch.object(target, name, new)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.dict(os.environ, AK_GMAIL="us@gmail.com", AK_GMAIL_APP_PASSWORD="abcd efgh", PIPELINE="test", OEM_AUTO_SEND="0")
        p.start()
        self.addCleanup(p.stop)
        store._req("PATCH", "pipeline_jobs", params={"status": "in.(queued,running)"}, body={"status": "cancelled"})
        store._req("PATCH", "oem_requests", params={"status": "neq.skipped"}, body={"status": "skipped"})
        Oem.ref += 1
        self.case = cases.go_ahead({"bid_ref": f"GEM/2026/B/{Oem.ref}", "title": "Markin Cloth", "org": "ECL", "end_at": "2027-06-30T12:00:00+05:30"})[0]
        self.id = self.case["id"]
        cases.log(self.id, "read", **copy.deepcopy(READ))
        cases.move(self.id, ("collecting",), "needs_oem")
        chat.clear()

    # ── helpers ──
    def work(self, kinds=("oem", "mail", "drive")):
        for _ in range(9):
            store._req("PATCH", "pipeline_jobs", params={"status": "eq.queued"}, body={"run_after": "2020-01-01T00:00:00Z"})
            job = cases.claim(kinds)
            if not job:
                return
            worker.run(job)

    def draft(self):
        cases.enqueue(self.id, "oem")
        self.work()
        return cases.requests(self.id)[0]

    def tap(self, data):
        _, verb, rid, v = data.split(":")
        return bot.request_action(verb, int(rid), int(v))

    def button(self, buttons, word):
        return next(d for t, d in buttons if word in t)

    def send(self):
        r = self.draft()
        self.tap(f"o:send:{r['id']}:1")
        self.work()
        return cases.request(r["id"])

    def answer(self, text="Yes, we can.", sender="Mill <sales@mill.co.in>", to=None, files=(), **headers):
        m = EmailMessage()
        m["From"], m["Message-ID"] = sender, f"<a{len(self.mail.inbox)}@mill>"
        m["Subject"] = headers.pop("Subject", "Re: bid")
        if to:
            m["In-Reply-To"] = to
        for k, v in headers.items():
            m[k.replace("_", "-")] = v
        m.set_content(text)
        for name, data in files:
            m.add_attachment(data, maintype="application", subtype="pdf", filename=name)
        self.mail.inbox.append(m)
        self.said.clear()
        chat.pings.clear()
        worker.check_inbox()
        self.assertEqual(self.said, [])  # answers reach the owner only through the card
        return chat.pings[-1] if chat.pings else None

    # ── finding ──
    def test_address_must_stand_on_the_companys_own_site(self):
        self.assertEqual(oem.address(self.found[0]), ("sales@mill.co.in", "https://mill.co.in/contact-us"))
        self.assertIsNone(oem.address(dict(self.found[0], website="https://nomail.in", contact_page="https://mill.co.in/contact-us")))
        self.web["https://nomail.in"] = "agent@other.com logo@2x.png noreply@nomail.in"
        self.assertIsNone(oem.address(self.found[1]))
        self.web["https://nomail.in"] = "Mail: nomailmills@gmail.com."
        self.assertEqual(oem.address(self.found[1])[0], "nomailmills@gmail.com")

    def test_the_sales_desk_beats_hr_and_customer_care(self):
        page = "corphr@mill.co.in customercare@mill.co.in cs@mill.co.in vikram@mill.co.in info@mill.co.in sales.north@mill.co.in purchase@mill.co.in"
        self.web["https://mill.co.in"] = page
        self.assertEqual(oem.address(self.found[0])[0], "sales.north@mill.co.in")
        self.web["https://mill.co.in"] = "corphr@mill.co.in customercare@mill.co.in vikram@mill.co.in"
        self.assertEqual(oem.address(self.found[0])[0], "vikram@mill.co.in")
        self.web["https://mill.co.in"] = "corphr@mill.co.in customercare@mill.co.in"
        self.assertEqual(oem.address(self.found[0])[0], "customercare@mill.co.in")

    def test_sister_domain_beats_a_dealers_free_address(self):
        page = "dealer1380@gmail.com info@otherdealer.com sales.mfd@labindia.com"
        self.web = {"https://labindia-analytical.com": page}
        self.found = [{"name": "Lab", "website": "https://labindia-analytical.com", "contact_page": "", "why": ""}]
        self.assertEqual(self.draft()["email"], "sales.mfd@labindia.com")
        self.assertNotIn("free mail", bot.case_action("emails", self.id)[0][0])
        row = dict(cases.requests(self.id)[0], email="dealer1380@gmail.com")
        self.assertIn("free mail", bot._card(row)[0])

    def test_home_network_and_listing_sites_are_never_opened(self):
        for ip in ("192.168.29.19", "127.0.0.1", "10.0.0.2", "169.254.1.1", "::1"):
            with mock.patch.object(oem.socket, "getaddrinfo", lambda *a, ip=ip: [(0, 0, 0, "", (ip, 0))]):
                self.assertFalse(oem._public("https://mill.co.in"))
        with mock.patch.object(oem.socket, "getaddrinfo", lambda *a: [(0, 0, 0, "", ("8.8.8.8", 0))]):
            self.assertTrue(oem._public("https://mill.co.in/x"))
            for url in ("ftp://mill.co.in", "http://mill.co.in:8123/", "file:///etc/passwd", "http://u:p@mill.co.in"):
                self.assertFalse(oem._public(url))

    def test_drafts_are_shown_and_nothing_is_sent(self):
        r = self.draft()
        self.assertEqual((r["status"], r["email"]), ("draft", "sales@mill.co.in"))
        self.assertEqual(self.said, [])  # the card says there are drafts; the email itself comes on a tap
        self.assertIn("✉️ Emails (1)", chat.card(self.id)[1])
        self.assertIn("send 1 email(s)", chat.pings[-1])
        text, buttons = bot.case_action("emails", self.id)[0]
        for part in ("sales@mill.co.in", "TEST MODE", "us@gmail.com", "Mill &lt;Ltd&gt;", "contact-us", "GSM 160", "A Person", "BIS licence", f"[Ref GB-{r['id']}]"):
            self.assertIn(part, text)
        self.assertEqual([t for t, _ in buttons], ["📤 Send", "✏️ Edit", "⏭ Skip"])
        self.assertIn("No Mail", casecard.details(casecard.look(self.id)))
        self.assertEqual(self.mail.sent, [])
        self.assertIn("draft", bot.show_case(self.id)[0])

    def test_after_go_ahead_the_emails_go_by_themselves_with_one_summary(self):
        self.found.append({"name": "Loom", "website": "https://loom.in", "contact_page": "", "why": ""})
        self.web["https://loom.in"] = "info@loom.in"
        with mock.patch.dict(os.environ, OEM_AUTO_SEND="1"):
            cases.enqueue(self.id, "oem")
            self.work()
        self.assertEqual(sorted(to[0] for to, _ in self.mail.sent), ["us@gmail.com", "us@gmail.com"])  # test mode: to ourselves
        self.assertEqual([r["status"] for r in cases.requests(self.id)], ["sent", "sent"])
        self.assertEqual(len(chat.pings), 1)
        self.assertIn("✉️ <b>Emailed 2 maker(s):</b> Mill &lt;Ltd&gt;, Loom", chat.pings[0])
        self.assertEqual(self.said, [])
        self.assertNotIn("Emails (", " ".join(chat.card(self.id)[1]))

    def test_the_summary_still_comes_when_one_email_fails(self):
        self.found.append({"name": "Loom", "website": "https://loom.in", "contact_page": "", "why": ""})
        self.web["https://loom.in"] = "info@loom.in"
        real = self.mail.send_message

        def send(m, sender, to):
            if "info@loom.in" in m["Subject"]:  # test mode names the real address in the subject
                raise smtplib.SMTPRecipientsRefused({to[0]: (550, b"no")})
            real(m, sender, to)
        self.mail.send_message = send
        with mock.patch.dict(os.environ, OEM_AUTO_SEND="1"):
            cases.enqueue(self.id, "oem")
            self.work()
        statuses = {r["oem"]: r["status"] for r in cases.requests(self.id)}
        self.assertEqual(statuses, {"Mill <Ltd>": "sent", "Loom": "draft"})
        self.assertTrue(any("Emailed 1 maker(s)" in p and "Mill" in p for p in chat.pings), chat.pings)

    def test_no_maker_with_an_address_is_said_once(self):
        self.found = self.found[1:]
        with mock.patch.dict(os.environ, OEM_AUTO_SEND="1"):
            cases.enqueue(self.id, "oem")
            self.work()
        self.assertEqual(len(chat.pings), 1)
        self.assertIn("🔍 No maker with an email address found (1 without one, see Details)", chat.pings[0])

    def test_the_email_fits_goods_and_services(self):
        r = self.draft()
        self.assertEqual(r["subject"], f"Authorisation and quotation for government bid GEM/2026/B/{Oem.ref}: Markin Cloth")
        self.assertIn("supply this item", r["body"])
        read = copy.deepcopy(READ)
        service = dict(self.case, title="Custom Bid for Services - Annual maintenance of the gas detection system at the main laboratory")
        mail = oem.draft(service, read, US)
        self.assertTrue(mail["subject"].endswith(": Annual maintenance of the gas detection system at the main"))
        self.assertIn("offer your service", mail["body"])
        self.assertIn("provide this service", mail["body"])
        self.assertNotIn("freight", mail["body"])
        self.assertNotIn(":", oem.draft(dict(self.case, title="Item 1 , Item 2"), read, US)["subject"].split(str(Oem.ref))[1])

    def test_a_named_brand_is_asked_with_its_partners_only(self):
        read = copy.deepcopy(READ)
        read["facts"] += [{"field": "make", "value": "Honeywell"}, {"field": "model", "value": "HC900"}]
        self.found = [{"name": "Other Maker", "website": "https://mill.co.in", "contact_page": "", "why": "", "role": "maker"},
                      {"name": "Partner", "website": "https://loom.in", "contact_page": "", "why": "", "role": "partner"},
                      {"name": "Honeywell", "website": "https://hw.in", "contact_page": "", "why": "", "role": "brand"}]
        got = oem.find(self.case, read, [])
        self.assertEqual([c["name"] for c in got], ["Honeywell", "Partner"])
        self.assertIn("names the brand Honeywell (model HC900)", self.ask.call_args.args[2][0]["text"])
        read["facts"][-2]["value"] = "Honeywell or equivalent"
        self.assertEqual(oem.fixed_brand(self.case, read), "")
        self.assertEqual(len(oem.find(self.case, read, [])), 2)  # the search itself named a brand: still only it and its partners
        for c in self.found:
            c["role"] = "maker"
        self.assertEqual(len(oem.find(self.case, read, [])), 3)  # an open brand: anyone who makes it

    def test_at_most_three_at_once(self):
        self.found = [{"name": f"M{i}", "website": f"https://m{i}.in", "contact_page": "", "why": ""} for i in range(6)]
        self.web = {f"https://m{i}.in": f"info@m{i}.in" for i in range(6)}
        self.draft()
        self.assertEqual(len(cases.requests(self.id)), 3)
        self.assertIn("already", bot.add_oem(f"/oem {self.id} x@y.com Y")[0])
        cases.enqueue(self.id, "oem")
        self.work()
        self.assertEqual((len(cases.requests(self.id)), self.ask.call_count), (3, 1))

    # ── sending ──
    def test_test_mode_writes_only_to_ourselves(self):
        r = self.send()
        (to, m), = self.mail.sent
        self.assertEqual((to, m["To"]), (["us@gmail.com"], "us@gmail.com"))
        self.assertIn("[TEST, meant for sales@mill.co.in]", m["Subject"])
        self.assertEqual((r["status"], r["test_mode"], m["Message-ID"]), ("sent", True, r["message_id"]))

    def test_live_mode(self):
        with mock.patch.dict(os.environ, PIPELINE="live"):
            self.send()
        (to, m), = self.mail.sent
        self.assertEqual((to, m["Subject"].startswith("Authorisation")), (["sales@mill.co.in"], True))

    def test_tapped_in_test_mode_stays_a_test(self):
        r = self.draft()
        self.tap(f"o:send:{r['id']}:1")
        with mock.patch.dict(os.environ, PIPELINE="live"):
            self.work()
        self.assertEqual(self.mail.sent[0][0], ["us@gmail.com"])

    def test_no_tap_no_mail(self):
        r = self.draft()
        for n in (0, 1):
            with self.assertRaises(mailer.Refused):
                mailer.send(r["id"], n)
        self.assertEqual(self.mail.sent, [])

    def test_double_tap_and_old_version(self):
        r = self.draft()
        new, = bot.edit_request(r["id"], 1, "To: Boss@Mill.co.in\nPlease send us a letter for this bid.")
        self.assertIn("boss@mill.co.in", new[0])
        self.assertIn("given by you", new[0])
        self.assertIn("out of date", self.tap(f"o:send:{r['id']}:1")[0])
        self.tap(self.button(new[1], "Send"))
        self.tap(self.button(new[1], "Send"))
        self.work()
        self.assertEqual(len(self.mail.sent), 1)
        self.assertEqual(self.mail.sent[0][1].get_content().strip(), "Please send us a letter for this bid.")

    def test_edit_by_replying(self):
        r = self.draft()
        (how, kind), = self.tap(f"o:edit:{r['id']}:1")
        self.assertEqual(kind, "reply")
        with mock.patch.object(bot.CASE_WORKERS, "submit", lambda f, reply, work, *card: self.said.append(work())):
            bot.on_message({"text": "Subject: New words", "reply_to_message": {"text": re.sub("<.*?>", "", how)}})
        got = cases.request(r["id"])
        self.assertEqual((got["subject"], got["body"], got["draft_version"]), ("New words", r["body"], 2))
        self.assertIn("not an email", bot.edit_request(r["id"], 2, "To: a@b.com, c@d.com")[0])
        self.assertIn("Too long", bot.edit_request(r["id"], 2, "x" * 3000)[0])
        self.assertIn("newest", bot.edit_request(r["id"], 1, "old")[0])

    def test_cut_off_after_sending_is_not_sent_again(self):
        r = self.draft()
        self.tap(f"o:send:{r['id']}:1")
        with mock.patch.object(cases, "change_request", side_effect=RuntimeError("Supabase away")):
            worker.run(cases.claim(["mail"]))
        self.work()
        self.assertEqual((len(self.mail.sent), cases.request(r["id"])["status"]), (1, "sent"))

    def test_line_breaks_while_sending(self):
        self.mail.trouble = ("after", smtplib.SMTPServerDisconnected("x"))  # it did arrive
        self.assertEqual(self.send()["status"], "sent")

    def test_unsure_asks_the_owner(self):
        self.mail.trouble = smtplib.SMTPServerDisconnected("x")
        r = self.send()
        self.assertEqual((r["status"], self.mail.sent), ("unsure", []))
        self.work()
        self.assertEqual(self.mail.sent, [])
        new, = self.tap(self.button(self.said[-1][1], "draft"))
        self.tap(self.button(new[1], "Send"))
        self.work()
        self.assertEqual(len(self.mail.sent), 1)

    def test_refused_address_goes_back_to_draft(self):
        self.mail.trouble = smtplib.SMTPRecipientsRefused({})
        r = self.send()
        self.assertEqual((r["status"], r["draft_version"]), ("draft", 2))

    def test_wrong_password_waits_and_keeps_the_tap(self):
        self.mail.login_ok = False
        r = self.send()
        self.assertEqual(r["status"], "sending")
        self.assertEqual(len([t for t, _ in self.said if "app password" in t]), 1)
        self.mail.login_ok = True
        self.work()
        self.assertEqual(len(self.mail.sent), 1)

    def test_not_set_up_keeps_the_draft(self):
        r = self.draft()
        with mock.patch.dict(os.environ, AK_GMAIL_APP_PASSWORD=""):
            self.assertIn("not set up", self.tap(f"o:send:{r['id']}:1")[0])
            worker.check_inbox()
        self.assertEqual(cases.request(r["id"])["status"], "draft")

    def test_case_dropped_before_the_mail_goes(self):
        r = self.draft()
        self.tap(f"o:send:{r['id']}:1")
        cases.move(self.id, ("needs_oem",), "dropped")
        self.work()
        self.assertEqual((self.mail.sent, cases.request(r["id"])["status"]), ([], "skipped"))

    # ── answers ──
    def test_answer_with_a_letter(self):
        r = self.send()
        letter = make_pdf([f"We authorise M/s Test Firm for bid GEM/2026/B/{Oem.ref}. " + "Signed by the manufacturer. " * 5])
        ping = self.answer("Yes.\n\nOn Mon, X wrote:\n> old words", to=r["message_id"], files=[("maf.pdf", letter), ("../../x.pdf", make_pdf(["For another bid. " * 9]))])
        self.assertIn("Green flag", ping)
        reply = cases.request(r["id"])["reply"]
        self.assertEqual(reply["text"], "Yes.")
        self.assertIn("maf.pdf – names this bid and our firm", reply["papers"][0])
        self.assertIn("x.pdf – ⚠️ does not name the bid number or our firm's name", reply["papers"][1])
        self.assertEqual((cases.request(r["id"])["status"], cases.find("id", self.id)["state"]), ("received", "preparing"))
        chat.pings.clear()
        worker.check_inbox()
        self.assertEqual(chat.pings, [])  # the same email is not handled twice
        kinds = [d["kind"] for d in worker.deep_read.load_docs(self.id)[0]]
        self.assertNotIn("oem_letter", kinds)

    def test_answer_that_is_only_a_scan(self):
        r = self.send()
        with mock.patch.object(worker.pdf, "_ocr", lambda *a: {}):
            ping = self.answer("", to=r["message_id"], files=[("scan.pdf", make_pdf(["", ""])), ("half.pdf", make_pdf(["Dear Sir, we agree to this. " * 5, ""]))])
        papers = cases.request(r["id"])["reply"]["papers"]
        self.assertIn("scan.pdf – I can't read it", papers[0])
        self.assertIn("(some pages could not be read)", papers[1])
        self.assertEqual(cases.request(r["id"])["status"], "replied")  # not clearly the letter: the owner looks
        self.assertIn("sent scan.pdf, half.pdf: is it the letter?", ping)
        self.assertIn("📬 Answers", chat.card(self.id)[1])
        self.assertIn("scan.pdf", bot.case_action("answers", self.id)[0][0])

    def test_kinds_of_mail(self):
        r = self.send()
        mid = r["message_id"]
        for mail in ({"text": "Offer!", "sender": "spam@shop.com", "Subject": "Sale"}, {"text": "Away", "to": mid, "Auto_Submitted": "auto-replied"},
                     {"text": "News", "sender": "news@mill.co.in", "Subject": "Newsletter"}):
            self.assertIsNone(self.answer(**mail))
        self.assertEqual((cases.request(r["id"])["status"], len(self.mail.sent)), ("sent", 1))  # kept waiting, nothing written
        self.assertIsNone(self.answer("Lost thread", sender="owner@gmail.com", Subject=f"bid [Ref GB-{r['id']}]"))
        self.assertEqual(cases.request(r["id"])["status"], "replied")

    def test_bounce(self):
        r = self.send()
        self.assertIsNone(self.answer("Not found", sender="mailer-daemon@googlemail.com", to=r["message_id"]))
        self.assertEqual(cases.request(r["id"])["status"], "bounced")
        self.assertTrue(store._req("GET", "pipeline_jobs", params={"case_id": f"eq.{self.id}", "kind": "eq.oem", "status": "eq.queued"}))
        new, = bot.add_oem(f"/oem {self.id} sales@mill.co.in Mill")
        self.assertIn("v2", new[0])

    def test_our_own_test_mail_is_no_answer_but_our_reply_to_it_is(self):
        r = self.send()
        self.mail.inbox.append(self.mail.sent[0][1])
        self.said.clear()
        worker.check_inbox()
        self.assertEqual(self.said, [])
        self.answer("I play the mill", sender="us@gmail.com", to=r["message_id"])
        self.assertEqual(cases.request(r["id"])["status"], "replied")

    def test_refused(self):
        r = self.send()
        text, = self.tap(f"o:refused:{r['id']}:0")
        self.assertIn("looking for other makers", text)
        self.assertTrue(store._req("GET", "pipeline_jobs", params={"case_id": f"eq.{self.id}", "kind": "eq.oem", "status": "eq.queued"}))

    # ── reminders ──
    def test_two_follow_ups_go_by_themselves_a_day_apart(self):
        with mock.patch.object(oem.cases, "enqueue") as later:
            oem.remind_later({"id": 1, "case_id": 2}, 1)
        self.assertEqual(later.call_args.kwargs["after_minutes"], 24 * 60)
        r = self.send()
        self.said.clear()
        with mock.patch.object(oem, "minutes_to_working_day", lambda: 0):
            self.work(("remind", "mail"))  # skips the waits
            self.work(("remind", "mail"))
        self.assertEqual(len(self.mail.sent), 3)  # two at most
        for n, (_, m) in enumerate(self.mail.sent[1:], 1):
            self.assertEqual(m["In-Reply-To"], r["message_id"])
            self.assertIn("Follow-up", m["Subject"])
            self.assertIn("last follow-up" if n == 2 else "gentle follow-up", m.get_content())
        self.assertEqual(self.said, [])  # quietly
        self.assertIn("out of date", self.tap(f"o:remind:{r['id']}:1")[0])  # a button from before does nothing
        self.answer("ok", to=self.mail.sent[-1][1]["Message-ID"])
        self.assertEqual(cases.requests(self.id)[0]["status"], "replied")

    def test_no_follow_up_on_a_sunday(self):
        self.assertEqual(oem.minutes_to_working_day(datetime(2026, 12, 21, 9, 0, tzinfo=oem.IST)), 0)
        self.assertEqual(oem.minutes_to_working_day(datetime(2026, 12, 27, 14, 30, tzinfo=oem.IST)), 19.5 * 60)
        self.send()
        with mock.patch.object(oem, "minutes_to_working_day", lambda: 600):
            self.work(("remind", "mail"))
        self.assertEqual(len(self.mail.sent), 1)
        self.assertEqual(cases.requests(self.id)[0]["reminders"], 0)
        self.answer("ok", to=self.mail.sent[-1][1]["Message-ID"])
        self.assertEqual(cases.requests(self.id)[0]["status"], "replied")

    def test_no_follow_up_after_an_answer(self):
        r = self.send()
        self.answer(to=r["message_id"])
        self.said.clear()
        with mock.patch.object(oem, "minutes_to_working_day", lambda: 0):
            self.work(("remind", "mail"))
        self.assertEqual((self.said, len(self.mail.sent)), ([], 2))  # our request and our answer to them, no follow-up

    # ── writing back ──
    def test_every_answer_gets_our_details_and_whom_to_call(self):
        contact = dict(US, contact={"name": "Kishan", "title": "Client Relations", "phone": "9000000002"})
        with mock.patch.object(oem, "firm", lambda: contact), mock.patch.object(worker.forms, "details", lambda: {"address": "Bank More, Dhanbad"}):
            r = self.send()
            self.assertIn("Kishan\nClient Relations\nTest Firm\nPhone: 9000000002", self.mail.sent[0][1].get_content())
            text = self.answer("Kindly share your contact details and address.", to=r["message_id"])
        (to,), m = self.mail.sent[-1]
        body = m.get_content()
        self.assertEqual(to, "us@gmail.com")  # test mode
        self.assertTrue(m["Subject"].startswith("[TEST, meant for sales@mill.co.in] Re: "))
        self.assertEqual(m["In-Reply-To"], "<a0@mill>")
        self.assertIn(r["message_id"], m["References"])
        for part in ("Kishan, Client Relations", "Phone - 9000000002", "Bank More, Dhanbad", "us@gmail.com", "please call Kishan on 9000000002"):
            self.assertIn(part, body)
        self.assertIsNone(text)  # written back quietly

    def test_writing_back_keeps_everyone_on_the_thread(self):
        r = self.send()
        with mock.patch.dict(os.environ, PIPELINE="live"):
            cases.change_request(r["id"], ("sent",), test_mode=False)
            self.answer("Please see attached.", to=r["message_id"], To="US@gmail.com, boss@mill.co.in", Cc="Sales <sales@mill.co.in>, desk@mill.co.in, boss@mill.co.in",
                        Reply_To="omkar@mill.co.in")
        to, m = self.mail.sent[-1]
        self.assertEqual((m["To"], m["Cc"]), ("omkar@mill.co.in", "boss@mill.co.in, sales@mill.co.in, desk@mill.co.in"))
        self.assertEqual(to, ["omkar@mill.co.in", "boss@mill.co.in", "sales@mill.co.in", "desk@mill.co.in"])
        self.assertEqual(mailer.reply_all({"From": "x"}, "Sales@Mill.co.in"), ("sales@mill.co.in", []))

    def test_a_signature_logo_is_no_document(self):
        m = EmailMessage()
        m.set_content("We will get back to you.")
        m.add_attachment(b"x" * 500, maintype="image", subtype="png", filename="image.png")
        m.add_attachment(b"x" * 500, maintype="image", subtype="png", filename="logo.png", disposition="inline")
        m.add_attachment(b"x" * 200_000, maintype="image", subtype="jpeg", filename="letter.jpg")
        m.add_attachment(b"%PDF-1.4", maintype="application", subtype="pdf", filename="maf.pdf")
        self.assertEqual([n for n, _ in mailer.attachments(m)], ["letter.jpg", "maf.pdf"])

    def test_writing_back_stops_after_three(self):
        r = self.send()
        for n in range(4):
            text = self.answer(f"Question {n}?", to=r["message_id"])
        self.assertEqual(len(self.mail.sent), 1 + oem.MAX_ANSWERS)
        self.assertIn("please reply yourself", text)

    def test_a_plain_no_is_marked_and_others_are_looked_for(self):
        r = self.send()
        self.assertIsNone(self.answer("Regret for this item.\n\nRegards", to=r["message_id"]))
        self.assertEqual(cases.request(r["id"])["status"], "refused")
        self.assertEqual(len(self.mail.sent), 1)  # no answer to a no
        self.assertEqual(chat.pings, [])  # a no is shown on the card only
        self.assertTrue(store._req("GET", "pipeline_jobs", params={"case_id": f"eq.{self.id}", "kind": "eq.oem", "status": "eq.queued"}))
        self.assertFalse(oem.declined("Yes we can supply. " + "x" * 700 + " we regret nothing"))
        self.assertTrue(oem.declined("Sorry, we do not deal in this product."))

    def test_the_owner_is_asked_only_when_no_maker_is_left(self):
        case, no = {"state": "needs_oem"}, [{"status": "refused"}]
        self.assertFalse(oem.out_of_makers(case, no, {"made": 3}))  # the bot is looking for others
        self.assertTrue(oem.out_of_makers(case, no, {"made": 0}))
        self.assertTrue(oem.out_of_makers(case, no * oem.MAX_ASKED, {"made": 3}))
        self.assertFalse(oem.out_of_makers(case, no + [{"status": "sent"}], {"made": 0}))

    def test_no_more_than_nine_makers_per_bid(self):
        with mock.patch.object(oem, "MAX_ASKED", 1):
            r = self.send()
            cases.change_request(r["id"], ("sent",), status="refused")
            self.found.insert(0, {"name": "Loom", "website": "https://loom.in", "contact_page": "", "why": ""})
            self.web["https://loom.in"] = "info@loom.in"
            cases.enqueue(self.id, "oem")
            self.work()
        self.assertEqual(len(cases.requests(self.id)), 1)

    def test_continue_anyway_starts_the_search(self):
        cases.move(self.id, ("needs_oem",), "blocked", blocker={"items": [], "next": "needs_oem"})
        bot.case_action("go", self.id)
        self.work()
        self.assertEqual(len(cases.requests(self.id)), 1)


if __name__ == "__main__":
    unittest.main()
