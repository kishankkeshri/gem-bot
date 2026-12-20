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
