"""Poll the frozen ENA simulator using closed public candles; never transmit orders."""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from urllib.error import URLError

import numpy as np
import pandas as pd

from orderflow_edge_lab.ena_forward_shadow import build_forward_report, load_candidate
from orderflow_edge_lab.mexc_history import fetch_mexc_futures_klines

CANDIDATE = Path(__file__).resolve().parents[1] / "config/ena_mean_reversion_candidate_v1.json"
CANDIDATE_HASH = "f826261306c9239c6969e5346ec304df01fcce0a4c08b8bd5a1093fa1c635437"
COLUMNS = ["open", "high", "low", "close", "volume"]
HOUR = pd.Timedelta(hours=1)


def canonical_hash(frame):
    values = frame[COLUMNS].to_numpy(dtype="<f8", copy=True)
    return hashlib.sha256(values.tobytes(order="C")).hexdigest()


def encode(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))


def validate(frame, start, end):
    if not isinstance(frame.index, pd.DatetimeIndex) or frame.index.tz is None or end <= start:
        raise ValueError("invalid closed candle window")
    if len(frame) != (end - start) // HOUR or not frame.index.equals(
        pd.date_range(start, end - HOUR, freq="h")
    ):
        raise ValueError("missing, stale, duplicate, or unexpected hourly candles")
    prices = frame[COLUMNS].to_numpy(dtype=float)
    if not np.isfinite(prices).all() or (prices[:, :4] <= 0).any() or (prices[:, 4] < 0).any():
        raise ValueError("invalid candle values")
    if (frame["high"] < frame[["low", "open", "close"]].max(axis=1)).any() or (
        frame["low"] > frame[["open", "close"]].min(axis=1)
    ).any():
        raise ValueError("invalid candle high/low")


def step(db, pause, candidate, start, as_of, frame, mode):
    if pause.exists():
        return {"status": "PAUSED", "paper_only": True}
    end = as_of.floor("h")
    validate(frame, start, end)
    # Source validation precedes any journal write. One transaction owns cursor and fills.
    with closing(sqlite3.connect(db, isolation_level="IMMEDIATE", timeout=15)) as conn, conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS state
            (id INTEGER PRIMARY KEY CHECK(id=1), candidate TEXT NOT NULL, mode TEXT NOT NULL,
            cursor TEXT NOT NULL, bar_hash TEXT NOT NULL, snapshot TEXT NOT NULL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS fills
            (entry TEXT NOT NULL, kind TEXT NOT NULL, origin TEXT NOT NULL, payload TEXT NOT NULL,
            PRIMARY KEY(entry,kind))""")
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT candidate,mode,cursor,bar_hash,snapshot FROM state WHERE id=1").fetchone()
        last = frame.index[-1]
        previous = None
        if row:
            previous = pd.Timestamp(row[2])
            if row[:2] != (CANDIDATE_HASH, mode) or previous > last:
                raise ValueError("journal candidate/source mode mismatch or data rewind")
            if canonical_hash(frame.loc[:previous]) != row[3]:
                raise ValueError("closed source history changed; journal left unchanged")
            if previous == last:
                return {"status": "UNCHANGED", "paper_only": True, **json.loads(row[4])}

        report = build_forward_report(frame, candidate, as_of_utc=as_of)
        position = report["open_position"]
        events = []
        trades = report["completed_trades"]
        for trade in trades + ([position] if position else []):
            entry = trade["entry_time"]
            opening = {key: trade[key] for key in ("entry_time", "side", "entry_price", "stop_price")}
            events.append((entry, "entry", entry, opening))
            if "exit_time" in trade:
                events.append((entry, "exit", trade["exit_time"], trade))

        if pause.exists():
            return {"status": "PAUSED", "paper_only": True}
        for entry, kind, event_time, payload in events:
            when = pd.Timestamp(event_time)
            if previous is not None and when <= previous:
                recorded = conn.execute(
                    "SELECT payload FROM fills WHERE entry=? AND kind=?", (entry, kind)
                ).fetchone()
                if not recorded or recorded[0] != encode(payload):
                    raise ValueError("previous paper fill could not be reconciled")
                continue
            origin = "replay" if mode == "csv_replay" else (
                "bootstrap" if previous is None else ("catchup" if when < last else "observed_bar")
            )
            conn.execute("INSERT INTO fills VALUES (?,?,?,?)", (entry, kind, origin, encode(payload)))

        snapshot = {
            "source_mode": mode, "last_closed_bar_open_utc": last.isoformat(),
            "completed_paper_trades": len(trades), "open_paper_position": position,
        }
        conn.execute(
            "INSERT OR REPLACE INTO state VALUES (1,?,?,?,?,?)",
            (CANDIDATE_HASH, mode, last.isoformat(), canonical_hash(frame), encode(snapshot)),
        )
        return {"status": "BOOTSTRAPPED" if previous is None else "ADVANCED",
                "paper_only": True, **snapshot}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--pause-file", type=Path, required=True)
    parser.add_argument("--watch", action="store_true", help="Poll at minute 2 of each UTC hour.")
    parser.add_argument("--csv", type=Path, help="Offline replay; use a different journal.")
    parser.add_argument("--as-of", help="Explicit snapshot UTC time, offline replay only.")
    args = parser.parse_args()
    if bool(args.csv) != bool(args.as_of) or (args.csv and args.watch):
        parser.error("--csv requires --as-of and cannot be used with --watch")
    candidate, digest = load_candidate(CANDIDATE)
    if digest != CANDIDATE_HASH:
        parser.error("frozen ENA candidate bytes do not match")
    start = pd.Timestamp(candidate["forward_protocol"]["indicator_warmup_start_utc"])
    while True:
        try:
            if args.pause_file.exists():
                result = {"status": "PAUSED", "paper_only": True}
            elif args.csv:
                as_of = pd.to_datetime(args.as_of, utc=True)
                frame = pd.read_csv(args.csv, index_col="timestamp", float_precision="round_trip")
                frame.index = pd.to_datetime(frame.index, utc=True)
                result = step(args.db, args.pause_file, candidate, start, as_of, frame, "csv_replay")
            else:
                as_of = pd.Timestamp.now(tz="UTC")
                end = as_of.floor("h")
                if as_of < end + pd.Timedelta(minutes=2):
                    end -= HOUR
                    as_of = end
                frame = fetch_mexc_futures_klines(
                    "ENA_USDT", "1h", start.isoformat(), end.isoformat(), reject_duplicate_timestamps=True,
                )
                result = step(args.db, args.pause_file, candidate, start, as_of, frame, "mexc_public")
        except (ValueError, KeyError, OSError, URLError, sqlite3.Error) as exc:
            print(encode({"status": "BLOCKED", "paper_only": True, "reason": str(exc)}), flush=True)
            if not args.watch:
                return 2
            time.sleep(120)
            continue
        print(encode(result), flush=True)
        if result["status"] == "PAUSED":
            return 3
        if not args.watch:
            return 0
        now = pd.Timestamp.now(tz="UTC")
        next_poll = now.floor("h") + pd.Timedelta(minutes=2)
        if next_poll <= now:
            next_poll += HOUR
        while not args.pause_file.exists() and (next_poll - pd.Timestamp.now(tz="UTC")).total_seconds() > 0:
            time.sleep(min(5, max(0, (next_poll - pd.Timestamp.now(tz="UTC")).total_seconds())))


if __name__ == "__main__":
    raise SystemExit(main())
