"""The daily run and the button listener share data/state.json: neither may undo the other's change."""
import os
import sys
import tempfile
import unittest
from datetime import date
from multiprocessing import get_context
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gembot import state  # noqa: E402


def add(path, who):
    state.PATH = Path(path)
    for i in range(40):
        with state.edit() as st:
            st["bids"][f"{who}-{i}"] = {"status": "new"}


class SharedState(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = mock.patch.object(state, "PATH", Path(tmp.name) / "state.json")
        p.start()
        self.addCleanup(p.stop)

    def test_programs_writing_at_once_lose_nothing(self):
        ps = [get_context("spawn").Process(target=add, args=(str(state.PATH), w)) for w in "abcd"]
        [p.start() for p in ps]
        [p.join(30) for p in ps]
        self.assertEqual(len(state.load()["bids"]), 160)

    def test_an_error_inside_writes_nothing(self):
        with self.assertRaises(KeyError), state.edit() as st:
            st["bids"]["x"] = {}
            raise KeyError
        self.assertEqual(state.load(), {"bids": {}})

    def test_watch_tap_while_the_daily_run_sends(self):
        """The old code kept the tap only until the next card was saved."""
        import run_daily
        bids = [{"row": {"source": "gem", "external_id": str(i), "org": "X", "doc_url": "u"}, "best": {"rating": "GREEN"},
                 "end": date(2026, 12, 30), "f": lambda k: None, "focus": False} for i in range(3)]
        first = state.short_id("gem:0")

        def tg(token, method, **kw):
            if state.load()["bids"].get(first):  # the owner taps Watch on card 1 while card 2 and 3 go out
                with state.edit() as st:
                    st["bids"][first]["status"] = "watch"
            return {"message_id": 1}

        with mock.patch.dict(os.environ, TELEGRAM_BOT_TOKEN="t", TELEGRAM_CHAT_ID="1"), mock.patch("time.sleep"), \
                mock.patch.object(run_daily.cards, "tg", tg), mock.patch.object(run_daily.cards, "card", lambda *a: "card"), \
                mock.patch.object(run_daily.report, "item", lambda b: "item"):
            run_daily.send_cards(bids, [], date(2026, 12, 19), [], 3, header=False)
        got = state.load()["bids"]
        self.assertEqual([got[state.short_id(f"gem:{i}")]["status"] for i in range(3)], ["watch", "new", "new"])


if __name__ == "__main__":
    unittest.main()
