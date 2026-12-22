"""Telegram calls: a short outage is ridden out, and no error ever shows the bot's token."""
import unittest
from unittest import mock

import offline  # noqa: F401 - first
import requests

from gembot import cards

TOKEN = "123456:SECRET-token"


class Telegram(unittest.TestCase):
    def test_an_outage_is_retried_and_the_token_never_shown(self):
        down = requests.ConnectTimeout(f"HTTPSConnectionPool(host='api.telegram.org'): Max retries exceeded with url: /bot{TOKEN}/sendMessage")
        with mock.patch.object(cards.requests, "post", side_effect=down) as post, mock.patch.object(cards.time, "sleep") as sleep:
            with self.assertRaises(RuntimeError) as e:
                cards.tg(TOKEN, "sendMessage", chat_id=1, text="hi")
        self.assertNotIn("SECRET", str(e.exception))
        self.assertTrue(e.exception.__suppress_context__)  # a traceback won't show the original error with its URL
        self.assertEqual(post.call_count, len(cards.NET_WAITS) + 1)
        self.assertGreaterEqual(sum(c.args[0] for c in sleep.call_args_list), 7 * 60)

    def test_it_goes_through_once_telegram_is_back(self):
        ok = requests.Response()
        ok.status_code, ok._content = 200, b'{"ok": true, "result": {"message_id": 7}}'
        with mock.patch.object(cards.requests, "post", side_effect=[requests.ConnectionError("x"), ok]), mock.patch.object(cards.time, "sleep"):
            self.assertEqual(cards.tg(TOKEN, "sendMessage", chat_id=1, text="hi"), {"message_id": 7})


if __name__ == "__main__":
    unittest.main()
