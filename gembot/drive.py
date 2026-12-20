"""A Google Drive folder per case, in the firm's own account.

    Gem-bot bids/<bid number> <title>/1 Bid documents · 2 OEM · 3 To submit · 4 Final

The bot's permission (drive.file) covers only what it made itself. Everything it makes is tagged with its case and
role, and looked up by that tag before it is made: a job that runs twice makes no duplicates, and the owner is free
to rename or move things. Nothing is ever deleted.
"""
from __future__ import annotations

import mimetypes
import os

import requests

from gembot import cases, files
from gembot.cases import Wait

API = "https://www.googleapis.com/drive/v3/files"
UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
TOKEN = "https://oauth2.googleapis.com/token"
FOLDER = "application/vnd.google-apps.folder"
ROOT = "Gem-bot bids"
PARTS = {"bid": "1 Bid documents", "oem": "2 OEM", "submit": "3 To submit", "final": "4 Final"}
FOLDER_OF = {"oem_letter": "oem", "draft": "submit", "paper": "submit", "signed": "final"}  # every other kind: "bid"
OLD = "OLD - "


def enabled() -> bool:
    return bool(os.environ.get("GOOGLE_REFRESH_TOKEN"))


def link(folder_id: str) -> str:
    return f"https://drive.google.com/drive/folders/{folder_id}"


class Drive:
    def __init__(self):
        got = self._send("POST", TOKEN, data={
            "grant_type": "refresh_token", "refresh_token": os.environ["GOOGLE_REFRESH_TOKEN"],
            "client_id": os.environ["GOOGLE_CLIENT_ID"], "client_secret": os.environ["GOOGLE_CLIENT_SECRET"]}).json()
        self.auth = {"Authorization": f"Bearer {got['access_token']}"}

    def _send(self, method: str, url: str, **kw) -> requests.Response:
        try:
            r = requests.request(method, url, timeout=kw.pop("timeout", 60), **kw)
        except requests.RequestException as e:
            raise Wait(f"Drive unreachable ({e.__class__.__name__})", 10) from None
        if r.ok:
            return r
        try:
            err = r.json().get("error", "")
        except ValueError:
            err = ""
        reason = err if isinstance(err, str) else " ".join(e.get("reason", "") for e in err.get("errors", []))
        if r.status_code == 401 or reason == "invalid_grant":
            raise Wait("Drive sign-in ended", 720, "🔑 Google has ended my access to Drive. The sign-in has to be done once more "
                                                   "on the Mac (tools/drive_login.py). Everything else goes on.")
        if "storageQuotaExceeded" in reason:
            raise Wait("Drive is full", 720, "💾 Google Drive is full, so I can't save the bid's files there. Please free some space.")
        if r.status_code in (408, 429) or r.status_code >= 500 or "ateLimitExceeded" in reason:
            raise Wait(f"Drive busy ({r.status_code})", 10)
        raise RuntimeError(f"Drive {r.status_code}: {reason[:80]}")

    def tagged(self, case: str) -> dict:
        """-> {role: {"id", "name"}} of everything made for this case and not in the bin. The oldest wins."""
        out, page = {}, None
        while True:
            got = self._send("GET", API, headers=self.auth, params={
                "q": f"appProperties has {{ key='case' and value='{case}' }} and trashed = false", "orderBy": "createdTime",
                "pageSize": 1000, "fields": "nextPageToken,files(id,name,appProperties)", **({"pageToken": page} if page else {})}).json()
            for f in got["files"]:
                out.setdefault(f["appProperties"].get("role"), f)
            page = got.get("nextPageToken")
            if not page:
                return out

    def folder(self, have: dict, case: str, role: str, name: str, parent: "str | None" = None) -> str:
        if role not in have:
            have[role] = self._send("POST", API, headers=self.auth, params={"fields": "id,name"},
                                    json=_meta(case, role, name, parent, mimeType=FOLDER)).json()
        return have[role]["id"]

    def upload(self, case: str, role: str, name: str, parent: str, body: bytes) -> str:
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        start = self._send("POST", UPLOAD, headers=dict(self.auth, **{"X-Upload-Content-Type": mime}),
                           params={"uploadType": "resumable", "fields": "id"}, json=_meta(case, role, name, parent))
        return self._send("PUT", start.headers["Location"], data=body, headers={"Content-Type": mime}, timeout=600).json()["id"]

    def rename(self, file_id: str, name: str) -> None:
        self._send("PATCH", f"{API}/{file_id}", headers=self.auth, json={"name": name})


def _meta(case: str, role: str, name: str, parent: "str | None", **more) -> dict:
    return dict(more, name=name, appProperties={"case": case, "role": role}, **({"parents": [parent]} if parent else {}))


def root(api: Drive) -> str:
    return api.folder(api.tagged("root"), "root", "root", ROOT)


def sync(case: dict) -> None:
    """Make the case's folders and put every file where it belongs. A replaced file stays, marked OLD."""
    api, cid = Drive(), str(case["id"])
    have = api.tagged(cid)
    new = "folder" not in have
    if new:  # Google goes on listing what was inside a binned folder for a minute
        have = {}
    top = api.folder(have, cid, "folder", f"{case['bid_ref'].replace('/', '-')} {case['title'][:60]}", root(api) if new else None)
    if top != case["drive_folder_id"]:
        cases.update(case["id"], drive_folder_id=top)
    part = {role: api.folder(have, cid, role, name, top) for role, name in PARTS.items()}

    current = {f"file-{f['id']}": f for f in cases.files(case["id"]) if f["path"]}
    for role, f in current.items():
        if role in have:
            file_id = have[role]["id"]
            if have[role]["name"].startswith(OLD):  # current again
                api.rename(file_id, have[role]["name"][len(OLD):])
        elif new or not f["drive_file_id"]:  # else the owner binned it: leave it there
            file_id = api.upload(cid, role, _name(f), part[FOLDER_OF.get(f["kind"], "bid")], (files.CASES / cid / f["path"]).read_bytes())
        else:
            continue
        if file_id != f["drive_file_id"]:
            cases.set_drive_file(f["id"], file_id)
    for role, f in have.items():
        if role and role.startswith("file-") and role not in current and not f["name"].startswith(OLD):
            api.rename(f["id"], OLD + f["name"])


def _name(f: dict) -> str:
    ext = f["path"].rsplit(".", 1)[-1]
    name = f["name"].replace("/", "-")
    return name if ext == "bin" or name.lower().endswith("." + ext) else f"{name}.{ext}"
