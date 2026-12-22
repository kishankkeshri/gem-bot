"""Import before anything from the bot: no test can then reach the live project, Telegram, GeM or Gemini."""
import os
import sys
from pathlib import Path
from unittest import mock

assert os.environ["TEST_API"].startswith("http://127.0.0.1:")
os.environ.update(SUPABASE_URL=os.environ["TEST_API"], SUPABASE_SERVICE_ROLE_KEY=os.environ["TEST_KEY"], SUPABASE_SYNC="1",
                  PIPELINE="test", TELEGRAM_BOT_TOKEN="test", TELEGRAM_CHAT_ID="1", GEMINI_API_KEY="test", GEMINI_DEEP_API_KEY="",
                  GOOGLE_REFRESH_TOKEN="", AK_GMAIL="us@gmail.com", AK_GMAIL_APP_PASSWORD="")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import requests  # noqa: E402

from gembot import store  # noqa: E402

_request = requests.request


def _supabase(method, url, **kw):  # PostgREST alone serves at /, Supabase at /rest/v1
    assert url.startswith(os.environ["TEST_API"])
    return _request(method, url.replace("/rest/v1", ""), **kw)


store.requests = mock.Mock(wraps=requests, request=_supabase, ConnectionError=requests.ConnectionError)


def _blocked(*a, **kw):
    raise AssertionError("a test tried to reach the internet")


requests.Session.request_real = requests.Session.request
requests.Session.request = lambda self, method, url, **kw: (
    requests.Session.request_real(self, method, url, **kw) if url.startswith(os.environ["TEST_API"]) else _blocked())


class Chat:
    """What the case cards sent: messages by id, edits applied, pings in order. Reset with chat.clear()."""

    def __init__(self):
        self.clear()

    def clear(self):
        self.messages, self.pings, self.calls = {}, [], []

    def __call__(self, method, **data):
        self.calls.append(method)
        if method == "editMessageText":
            if data["message_id"] not in self.messages:
                raise RuntimeError("Telegram editMessageText 400: message to edit not found")
            self.messages[data["message_id"]] = data
            return {}
        mid = len(self.calls)
        self.messages[mid] = data
        if data.get("reply_to_message_id"):
            self.pings.append(data["text"])
        return {"message_id": mid}

    def card(self, case_id):
        """The text and buttons of the case's card as it stands now."""
        from gembot import casecard
        got = self.messages[casecard.message_id(case_id)]
        return got["text"], [b["text"] for row in __import__("json").loads(got["reply_markup"])["inline_keyboard"] for b in row]

    def taps(self, case_id):
        """The callback data of the card's buttons."""
        from gembot import casecard
        got = self.messages[casecard.message_id(case_id)]
        return [b["callback_data"] for row in __import__("json").loads(got["reply_markup"])["inline_keyboard"] for b in row]


chat = Chat()
from gembot import casecard  # noqa: E402

casecard._send = chat
