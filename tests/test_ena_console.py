import sys
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import ena_console as desk
sys.path.pop(0)
bot = desk.bot


class ConsoleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "paper.sqlite"
        self.t = bot.pd.Timestamp("2026-12-10T02:03Z")

    def test_round_trip_drawdown_and_alerts(self):
        def observe(side, bid, volume):
            book = dict(timestamp=self.t.timestamp()*1000, bids=[[bid, volume]], asks=[[bid+.0001, volume]])
            with patch.object(bot, "now", return_value=self.t), patch.object(
                    bot, "signal", return_value=(side, .1, "digest")), patch.object(bot, "market", return_value=book):
                bot.poll(self.db)
        observe(0, 1, 2000)
        self.t += bot.HOUR
        observe(1, 1, 2000)
        result = desk.snapshot(self.db, self.t)
        self.assertLess(result["state"]["equity_estimate"], bot.CAPITAL)
        observe(1, .8, 1)
        self.assertIn("Exit pending", desk.snapshot(self.db, self.t)["alerts"][0])
        observe(1, .8, 2000)
        result = desk.snapshot(self.db, self.t + bot.HOUR)
        self.assertEqual(result["gap_count"], 1)
        self.assertEqual(result["latest_gap"]["seconds"], 3600)
        self.assertEqual(result["completed"], 1)
        self.assertEqual([x[1] for x in result["events"]], ["EXIT", "ENTRY"])
        self.assertIn("stale", result["alerts"][0])
        self.assertAlmostEqual(result["drawdown"], -result["events"][0][-1]/bot.CAPITAL)

    def test_control_requires_same_origin_and_session_token(self):
        server = desk.server(self.db.parent, 0)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
        self.addCleanup(conn.close)
        conn.request("GET", "/state")
        token = bot.json.loads(conn.getresponse().read())["token"]
        for origin, value, code in [("https://example.org", token, 403),
                                    (f"http://127.0.0.1:{server.server_port}", "wrong", 403),
                                    (f"http://127.0.0.1:{server.server_port}", token, 204)]:
            conn.request("POST", "/pause", headers={"Origin": origin, "X-Console": value})
            self.assertEqual(conn.getresponse().status, code)
            self.assertEqual(self.db.with_suffix(".pause").exists(), code == 204)

    def test_stale_retries_keep_two_second_limit(self):
        detail = dict(symbol=bot.SYMBOL, state=0, settleCoin="USDT", contractSize=10, volUnit=1, minVol=1)
        stale = {"data": {"timestamp": 1}}
        fresh = {"data": {"timestamp": self.t.timestamp()*1000}}
        with patch.object(bot, "now", return_value=self.t), patch.object(bot.time, "sleep"), patch.object(
                bot, "_request_json", side_effect=[{"data": detail}, stale, fresh, {"data": detail}, stale, stale, stale]):
            self.assertEqual(bot.market(), fresh["data"])
            with self.assertRaisesRegex(ValueError, "older"):
                bot.market()
