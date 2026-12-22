"""Drive folders, against a fake Google Drive. Run with tests/run.sh."""
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import offline  # noqa: F401 - first
import requests

import bot
import worker
from gembot import cases, drive, files, store


class FakeDrive:
    """Remembers what was made. `fail` = {(method, part of the url): [answers to give first]}."""

    def __init__(self):
        self.made, self.calls, self.fail, self.waiting = {}, [], {}, {}

    def request(self, method, url, timeout=None, headers=None, params=None, data=None, **kw):
        self.calls.append((method, url))
        for (m, part), answers in self.fail.items():
            if m == method and part in url and answers:
                got = answers.pop(0)
                if isinstance(got, Exception):
                    raise got
                return self.answer(*got)
        if url == drive.TOKEN:
            return self.answer(200, {"access_token": "t"})
        if url.startswith("https://up/"):
            f = self.waiting[url]
            return self.answer(200, self.make(dict(f, body=data)))
        assert headers["Authorization"] == "Bearer t"
        if method == "GET":
            case = re.search(r"value='(\w+)'", params["q"]).group(1)
            hits = [f for f in self.made.values() if f["appProperties"]["case"] == case and not self.binned(f)]
            at = int(params.get("pageToken", 0))
            more = {"nextPageToken": str(at + 4)} if len(hits) > at + 4 else {}
            return self.answer(200, dict(files=[{k: f[k] for k in ("id", "name", "appProperties")} for f in hits[at:at + 4]], **more))
        if method == "PATCH":
            self.made[url.rsplit("/", 1)[1]].update(kw["json"])
            return self.answer(200, {})
        if url == drive.UPLOAD:
            place = f"https://up/{len(self.waiting)}"
            self.waiting[place] = kw["json"]
            return self.answer(200, {}, {"Location": place})
        return self.answer(200, self.make(kw["json"]))

    def make(self, meta):
        f = dict(meta, id=f"id{len(self.made)}")
        self.made[f["id"]] = f
        return {"id": f["id"], "name": f["name"]}

    def binned(self, f):  # Drive counts what is inside a binned folder as binned
        return f.get("binned") or any(self.binned(self.made[p]) for p in f.get("parents", []))

    def answer(self, code, body, headers=None):
        r = requests.Response()
        r.status_code, r._content = code, json.dumps(body).encode()
        r.headers.update(headers or {})
        return r

    def tree(self):
        def path(f):
            return "/".join([path(self.made[p]) for p in f.get("parents", [])] + [f["name"]])
        return sorted(path(f) for f in self.made.values() if not self.binned(f))


class Drive(unittest.TestCase):
    ref = 500_000

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.api, self.said = FakeDrive(), []
        fake = mock.Mock(wraps=requests, request=self.api.request, RequestException=requests.RequestException, Response=requests.Response)
        for p in (mock.patch.object(files, "CASES", Path(tmp.name) / "cases"), mock.patch.object(drive, "requests", fake),
                  mock.patch.object(worker, "say", lambda text, buttons=None, reply_to=None: self.said.append((text, buttons))),
                  mock.patch.object(worker, "HANDLERS", {"drive": worker.to_drive}),
                  mock.patch.dict(os.environ, GOOGLE_REFRESH_TOKEN="r", GOOGLE_CLIENT_ID="c", GOOGLE_CLIENT_SECRET="s")):
            p.start()
            self.addCleanup(p.stop)
        store._req("PATCH", "pipeline_jobs", params={"status": "in.(queued,running)"}, body={"status": "cancelled"})
        Drive.ref += 1
        self.case = cases.go_ahead({"bid_ref": f"GEM/2026/B/{Drive.ref}", "title": "Flex / banners"})[0]
        self.id = self.case["id"]
        self.top = f"{drive.ROOT}/GEM-2026-B-{Drive.ref} Flex / banners"
        self.folders = sorted([drive.ROOT, self.top] + [f"{self.top}/{p}" for p in drive.PARTS.values()])

    def keep(self, name, text):
        f = files.CASES / "in.txt"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
        files.keep(self.id, "buyer_doc", name, f)

    def work(self):
        cases.enqueue(self.id, "drive")
        store._req("PATCH", "pipeline_jobs", params={"status": "eq.queued"}, body={"run_after": "2020-01-01T00:00:00Z"})
        worker.run(cases.claim(worker.HANDLERS))
        return store._req("GET", "pipeline_jobs", params={"case_id": f"eq.{self.id}", "kind": "eq.drive", "order": "id.desc", "limit": "1"})[0]

    def bid_docs(self):
        return [p.split("1 Bid documents/")[1] for p in self.api.tree() if "1 Bid documents/" in p]

    def test_folders_and_files_once(self):
        self.keep("Scope (11.pdf)", "ten banners")
        self.assertEqual(self.work()["status"], "done")
        made = self.api.tree()
        self.assertEqual(made, sorted(self.folders + [f"{self.top}/1 Bid documents/Scope (11.pdf).txt"]))
        self.assertEqual([f["body"] for f in self.api.made.values() if "body" in f], [b"ten banners"])
        self.work()
        self.assertEqual(self.api.tree(), made)
        case, row = cases.find("id", self.id), cases.files(self.id)[0]
        self.assertEqual(self.api.made[case["drive_folder_id"]]["name"], self.top.split("/", 1)[1])
        self.assertIn(row["drive_file_id"], self.api.made)
        self.assertIn(drive.link(case["drive_folder_id"]), bot.show_case(self.id)[0])
        self.assertIn(drive.link(case["drive_folder_id"]), worker.title(case))
        self.assertEqual(self.said, [])

    def test_second_case_shares_the_root(self):
        self.work()
        self.case = cases.go_ahead({"bid_ref": f"GEM/2026/B/{Drive.ref}9", "title": "T"})[0]
        self.id = self.case["id"]
        self.work()
        self.assertEqual(self.api.tree().count(drive.ROOT), 1)

    def test_cut_off_after_the_upload_makes_no_second_copy(self):
        self.keep("a", "one")
        with mock.patch.object(cases, "set_drive_file", side_effect=RuntimeError("Supabase away")):
            self.assertEqual(self.work()["status"], "queued")
        self.assertEqual(self.work()["status"], "done")
        self.assertEqual(self.bid_docs(), ["a.txt"])
        self.assertTrue(cases.files(self.id)[0]["drive_file_id"])

    def test_replaced_file_stays_marked_old(self):
        self.keep("a", "one")
        self.work()
        self.keep("a", "two")
        self.work()
        self.work()
        self.assertEqual(self.bid_docs(), ["OLD - a.txt", "a.txt"])

    def test_our_forms_go_to_their_folders_and_lose_the_old_mark_when_current_again(self):
        self.keep("a", "one")
        for kinds in (("draft", "signed"), ("draft",), ("draft", "signed")):
            for kind in ("draft", "signed"):
                files.save(self.id, kind, {"Form.pdf": kind.encode()} if kind in kinds else {})
            self.work()
            self.assertIn(f"{self.top}/3 To submit/Form.pdf", self.api.tree())
            self.assertIn(f"{self.top}/4 Final/{'' if 'signed' in kinds else 'OLD - '}Form.pdf", self.api.tree())
        self.assertEqual(self.bid_docs(), ["a.txt"])

    def test_what_the_owner_does_is_respected(self):
        self.keep("a", "one")
        self.work()
        row = cases.files(self.id)[0]
        top = cases.find("id", self.id)["drive_folder_id"]
        self.api.made[top]["name"] = "My name"
        self.api.made[row["drive_file_id"]]["binned"] = True
        self.work()
        self.assertEqual(self.bid_docs(), [])
        self.assertEqual(cases.find("id", self.id)["drive_folder_id"], top)
        self.api.made[top]["binned"] = True  # the whole folder gone: a later run makes a full new one
        with mock.patch.object(self.api, "binned", lambda f: f.get("binned")):  # Google lists its contents a little longer
            self.work()
        self.assertEqual(self.bid_docs(), ["a.txt"])
        self.assertNotEqual(cases.find("id", self.id)["drive_folder_id"], top)

    def test_google_troubles(self):
        busy = [requests.ConnectionError("x"), (503, {}), (403, {"error": {"errors": [{"reason": "userRateLimitExceeded"}]}})]
        for trouble in busy:
            self.api.fail = {("POST", "/drive/v3/files"): [trouble]}
            job = self.work()
            self.assertEqual((job["status"], job["attempts"]), ("queued", 0))
        self.assertEqual(self.said, [])
        for trouble, words in (((400, {"error": "invalid_grant"}), "sign-in"),
                               ((403, {"error": {"errors": [{"reason": "storageQuotaExceeded"}]}}), "full")):
            self.said.clear()
            self.api.fail = {("POST", drive.TOKEN): [trouble] * 2}
            self.work(), self.work()
            self.assertEqual(len(self.said), 1)
            self.assertIn(words, self.said[0][0])
        self.assertEqual(self.work()["status"], "done")

    def test_refused_for_good_offers_retry(self):
        self.api.fail = {("POST", "/drive/v3/files"): [(403, {"error": {"errors": [{"reason": "insufficientPermissions"}]}})] * 3}
        for _ in range(3):
            self.work()
        self.assertEqual(self.said[0][1][0][1], f"c:drive:{self.id}")
        self.assertIn("Drive again", bot.case_action("drive", self.id)[0])

    def test_closed_case_is_left_alone(self):
        cases.move(self.id, ("collecting",), "dropped")
        self.assertEqual(self.work()["status"], "done")
        self.assertEqual(self.api.calls, [])


if __name__ == "__main__":
    unittest.main()
