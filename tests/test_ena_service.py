import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import ena_service as bot
sys.path.pop(0)


class ForwardServiceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "paper.sqlite"
        self.t = pd.Timestamp("2026-12-10T02:03Z")

    def poll(self, target=0, bid=1, volume=5000, delay=0):
        book = dict(timestamp=(self.t.timestamp() - delay) * 1000,
                    bids=[[bid, volume]], asks=[[bid + .0001, volume]])
        with patch.object(bot, "now", return_value=self.t), patch.object(
            bot, "signal", return_value=(target, .1, "digest")
        ), patch.object(bot, "market", return_value=book):
            return bot.poll(self.db)

    def enter(self, side=1):
        self.assertEqual(self.poll()["status"], "FLAT")
        self.t += bot.HOUR
        state = self.poll(side)
        self.assertEqual(state["status"], "ENTRY")
        self.assertEqual(state["position"]["units"], 40)
        return state

    def test_restart_and_stale_feed_never_duplicate_or_erase_position(self):
        position = self.enter()["position"]
        self.assertEqual(self.poll(delay=4)["status"], "BLOCKED")
        self.assertEqual(self.poll()["position"], position)
        with closing(sqlite3.connect(self.db)) as conn:
            rows = conn.execute("SELECT payload FROM observations").fetchall()
        self.assertEqual(sum(bot.json.loads(r[0])["status"] == "ENTRY" for r in rows), 1)

    def test_pause_keeps_exit_pending_even_after_rebound(self):
        self.enter()
        self.db.with_suffix(".pause").touch()
        self.assertEqual(self.poll(bid=.8, volume=1)["status"], "EXIT_BLOCKED")
        result = self.poll()
        self.assertEqual(result["status"], "EXIT")
        self.assertLess(result["realized"], 0)
        self.assertEqual(self.poll()["status"], "PAUSED")

    def test_short_gap_exit_latches_halt(self):
        self.enter(-1)
        result = self.poll(bid=3)
        self.assertTrue(result["halted"])
        self.assertIsNone(result["position"])
        self.t += bot.HOUR
        self.assertEqual(self.poll(1)["status"], "HALTED")

    def test_bootstrap_and_missed_windows_do_not_backfill(self):
        self.assertEqual(self.poll(1)["status"], "FLAT")
        self.t += 2 * bot.HOUR
        self.assertEqual(self.poll(-1)["status"], "FLAT")
        self.t += bot.HOUR + pd.Timedelta(minutes=4)
        self.assertEqual(self.poll(1)["status"], "FLAT")

    def test_invalid_signal_source_still_allows_stop(self):
        self.enter()
        self.t += bot.HOUR
        with patch.object(bot, "signal", side_effect=ValueError("revised")), patch.object(
            bot, "market", return_value=dict(timestamp=self.t.timestamp()*1000,
                                             bids=[[.7, 1000]], asks=[[.701, 1000]])
        ), patch.object(bot, "now", return_value=self.t):
            result = bot.poll(self.db)
        self.assertEqual(result["error"], "revised")
        self.assertEqual(result["status"], "EXIT")
