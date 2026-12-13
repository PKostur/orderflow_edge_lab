import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock
from contextlib import closing


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux supervisor")
class SupervisorTests(unittest.TestCase):
    def setUp(self):
        path = Path(__file__).resolve().parents[1] / "scripts/ena_supervisor.py"
        spec = importlib.util.spec_from_file_location("ena_supervisor", path)
        self.s = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.s)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_backup_retention_and_stable_first_snapshot(self):
        with closing(sqlite3.connect(self.root / "paper.sqlite")) as db:
            db.execute("CREATE TABLE observations(id INTEGER PRIMARY KEY, payload TEXT)")
            for i in range(1, 10):
                db.execute("INSERT INTO observations(payload) VALUES (?)", (json.dumps({"n": i}),))
                db.commit()
                self.s.backup(self.root, f"2026-12-{min(i,8):02}")
        self.assertEqual(len(list(self.root.glob("snapshot-*.sqlite"))), 7)
        self.assertFalse((self.root / "snapshot-2026-12-01.sqlite").exists())
        with closing(sqlite3.connect(self.root / "snapshot-2026-12-08.sqlite")) as backup:
            self.assertEqual(backup.execute("SELECT COUNT(*) FROM observations").fetchone()[0], 8)

    def test_timeout_and_delayed_restart_without_restarting_console(self):
        watch, console, replacement = [Mock(pid=i) for i in range(3)]
        for proc in (watch, console, replacement):
            proc.poll.return_value = None
        watch.returncode = -15
        watch.terminate.side_effect = lambda: setattr(watch.poll, "return_value", -15)
        stop = Mock()
        stop.is_set.side_effect = [False]*5 + [True]
        with patch.object(self.s, "STOP", stop), patch.object(
            self.s.time, "monotonic", side_effect=[0,121,126,131,136]
        ), patch.object(self.s.subprocess, "Popen", side_effect=[watch, console, replacement]) as launch:
            self.s.supervise(self.root, 8765)
        self.assertEqual(launch.call_count, 3)
        self.assertIn("watch", launch.call_args.args[0])
        watch.terminate.assert_called_once()
        replacement.terminate.assert_called_once()
        console.terminate.assert_called_once()
