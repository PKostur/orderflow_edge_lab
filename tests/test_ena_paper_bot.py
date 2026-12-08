import importlib.util
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pandas as pd

PATH = Path(__file__).resolve().parents[1] / "scripts/ena_paper_bot.py"
SPEC = importlib.util.spec_from_file_location("ena_paper_bot", PATH)
bot = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bot)


class EnaPaperBotTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "journal.db"
        self.pause = Path(tmp.name) / "PAUSE"
        self.start = pd.Timestamp("2026-09-01T00:00:00Z")
        self.frame = pd.DataFrame(
            [(2.0, 3.0, 1.0, 2.0, 10.0)] * 4,
            columns=bot.COLUMNS,
            index=pd.date_range(self.start, periods=4, freq="h"),
        )
        self.candidate, digest = bot.load_candidate(bot.CANDIDATE)
        self.assertEqual(digest, bot.CANDIDATE_HASH)

    def step(self, frame, end, mode="mexc_public"):
        return bot.step(self.db, self.pause, self.candidate, self.start, end, frame, mode)

    def fills(self):
        with closing(sqlite3.connect(self.db)) as conn:
            return conn.execute("SELECT kind,origin FROM fills ORDER BY kind").fetchall()

    @patch.object(bot, "build_forward_report")
    def test_restart_and_close_open_trade_exactly_once(self, build):
        opening = dict(entry_time=self.start.isoformat(), side="long", entry_price=2.0, stop_price=1.0)
        closed = dict(opening, exit_time=(self.start + 3 * bot.HOUR).isoformat(), exit_price=2.5)
        build.side_effect = [
            {"completed_trades": [], "open_position": opening},
            {"completed_trades": [closed], "open_position": None},
        ]
        for n, status in [(3, "BOOTSTRAPPED"), (3, "UNCHANGED"), (4, "ADVANCED"), (4, "UNCHANGED")]:
            result = self.step(self.frame.iloc[:n], self.start + n * bot.HOUR)
            self.assertEqual(result["status"], status)
        self.assertEqual(build.call_count, 2)
        self.assertEqual(self.fills(), [("entry", "bootstrap"), ("exit", "observed_bar")])
        self.db.replace(self.db.with_suffix(".moved"))

    def test_gap_duplicate_stale_or_future_bar_blocks_before_write(self):
        gappy = self.frame.drop(self.frame.index[1])
        duplicated = pd.concat([gappy, gappy.iloc[-1:]])
        for frame in [gappy, duplicated, self.frame.iloc[:3], self.frame.set_axis(self.frame.index + bot.HOUR)]:
            with self.assertRaisesRegex(ValueError, "hourly candles"):
                self.step(frame, self.start + 4 * bot.HOUR)
            self.assertFalse(self.db.exists())

    def test_pause_prevents_writes(self):
        self.pause.touch()
        self.assertEqual(self.step(self.frame, self.start + 4 * bot.HOUR)["status"], "PAUSED")
        self.assertFalse(self.db.exists())

    def test_source_revision_and_replay_mode_cannot_change_existing_journal(self):
        with patch.object(bot, "build_forward_report", return_value={"completed_trades": [], "open_position": None}):
            self.step(self.frame, self.start + 4 * bot.HOUR)
        before = self.db.read_bytes()
        revised = self.frame.copy()
        revised.iloc[1, 0] = 2.25
        with self.assertRaisesRegex(ValueError, "closed source history changed"):
            self.step(revised, self.start + 4 * bot.HOUR)
        with self.assertRaisesRegex(ValueError, "source mode"):
            self.step(self.frame, self.start + 4 * bot.HOUR, mode="csv_replay")
        self.assertEqual(self.db.read_bytes(), before)

    @patch.object(bot, "build_forward_report")
    def test_fill_mismatch_rolls_back(self, build):
        opening = dict(entry_time=self.start.isoformat(), side="long", entry_price=2.0, stop_price=1.0)
        build.side_effect = [
            {"completed_trades": [], "open_position": opening},
            {"completed_trades": [], "open_position": dict(opening, stop_price=1.1)},
        ]
        self.step(self.frame.iloc[:3], self.start + 3 * bot.HOUR)
        before = self.db.read_bytes()
        with self.assertRaisesRegex(ValueError, "could not be reconciled"):
            self.step(self.frame, self.start + 4 * bot.HOUR)
        self.assertEqual(self.db.read_bytes(), before)

        self.db.replace(self.db.with_suffix(".moved"))

    @patch("orderflow_edge_lab.mexc_history._request_json")
    def test_strict_source_rejects_duplicate_before_deduplication(self, request):
        from orderflow_edge_lab.mexc_history import MexcHistoryError

        times = [int((self.start + i * bot.HOUR).timestamp()) for i in range(200)]
        times.append(times[-1])
        request.return_value = {"data": {
            "time": times,
            **{name: [2.0] * len(times) for name in ("open", "high", "low", "close", "vol")},
        }}
        args = ("ENA_USDT", "1h", self.start.isoformat(), (self.start + 200 * bot.HOUR).isoformat())
        with self.assertRaisesRegex(MexcHistoryError, "duplicate MEXC candle timestamp"):
            bot.fetch_mexc_futures_klines(*args, request_pause_seconds=0, reject_duplicate_timestamps=True)
        self.assertEqual(len(bot.fetch_mexc_futures_klines(*args, request_pause_seconds=0)), 200)
