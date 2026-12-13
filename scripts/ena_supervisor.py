"""Supervise local paper-only processes on Linux. No broker connectivity."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import threading
import time

ROOT = Path(__file__).resolve().parent
STOP = threading.Event()


def log(event, **details):
    print(json.dumps(dict(event=event, utc=datetime.now(timezone.utc).isoformat(),
                          paper_only=True, **details)), flush=True)


def backup(directory, day):
    """Keep the seven latest validated daily snapshots on this host."""
    db = directory / "paper.sqlite"
    dest = directory / f"snapshot-{day}.sqlite"
    if dest.exists() or not db.exists():
        return
    temp = dest.with_suffix(".partial")
    temp.unlink(missing_ok=True)
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as src:
        with closing(sqlite3.connect(temp)) as out:
            src.backup(out)
            if out.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise ValueError("invalid backup")
            if not out.execute("SELECT 1 FROM observations LIMIT 1").fetchone():
                raise ValueError("empty journal")
    temp.replace(dest)
    for old in sorted(directory.glob("snapshot-????-??-??.sqlite"))[:-7]:
        old.unlink()
    log("BACKUP", path=str(dest))


def stop_child(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def observation(directory):
    db = directory / "paper.sqlite"
    if not db.exists():
        return None
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
        row = conn.execute("SELECT payload FROM observations ORDER BY id DESC LIMIT 1").fetchone()
        return json.loads(row[0]) if row else None


def supervise(directory, port):
    children = {}
    retry = dict(watch=0, console=0)
    started = 0
    last_alert = None
    next_backup = 0
    commands = {"watch": ["ena_service.py", "watch"], "console": ["ena_console.py", "--port", str(port)]}
    try:
        while not STOP.is_set():
            clock = time.monotonic()
            for name, (script, *args) in commands.items():
                child = children.get(name)
                if child and child.poll() is not None:
                    log("PROCESS_EXIT", name=name, code=child.returncode)
                    del children[name]
                    retry[name] = clock + 10
                if name not in children and clock >= retry[name]:
                    children[name] = subprocess.Popen(
                        [sys.executable, "-u", str(ROOT / script), *args, "--directory", str(directory)]
                    )
                    if name == "watch":
                        started = clock
                    log("START", name=name, pid=children[name].pid)
            try:
                row = observation(directory)
                age = (datetime.now(timezone.utc) - datetime.fromisoformat(row["heartbeat"])).total_seconds() if row else None
                if "watch" in children and clock - started > 120 and (age is None or age > 120):
                    log("WATCH_TIMEOUT", age=age)
                    stop_child(children["watch"])
                alert = ("NO_DATA" if not row else "STALE" if not 0 <= age <= 90 else
                         "HALTED" if row["halted"] else "EXIT_PENDING" if (row["position"] or {}).get("exit_pending")
                         else "BLOCKED" if row.get("error") else "OK")
                if alert != last_alert:
                    log("HEALTH", status=alert)
                    last_alert = alert
                if row and clock >= next_backup:
                    next_backup = clock + 300
                    backup(directory, datetime.now(timezone.utc).date())
            except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as exc:
                log("MONITOR_ERROR", reason=str(exc))
            STOP.wait(5)
    finally:
        for proc in children.values():
            stop_child(proc)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=Path("runtime/ena"))
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    os.umask(0o077)
    args.directory.mkdir(parents=True, exist_ok=True)
    with (args.directory / "supervisor.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("supervisor already active for this directory")
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: STOP.set())
        supervise(args.directory, args.port)


if __name__ == "__main__":
    main()
