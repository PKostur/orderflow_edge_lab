"""Forward-only ENA simulator. Public market reads and local SQLite only."""
import argparse
from contextlib import closing
import json
import math
from pathlib import Path
import sqlite3
import time

import pandas as pd

from ena_paper_bot import (
    CANDIDATE, CANDIDATE_HASH, HOUR, canonical_hash, encode,
    fetch_mexc_futures_klines, load_candidate, validate,
)
from orderflow_edge_lab.ena_forward_shadow import build_forward_target
from orderflow_edge_lab.ena_mean_reversion_risk import _atr
from orderflow_edge_lab.mexc_history import _request_json

BASE = "https://api.mexc.com/api/v1/contract/"
SYMBOL = "ENA_USDT"
POLICY = "ena-forward-sim-v1"
FEE = 0.001  # 10 bps each side, simulation assumption
SLIP = 0.0003
CAPITAL = 10_000.0
LIMIT = 100.0
RISK = 5.0
HALT_LOSS = 50.0


def now():
    return pd.Timestamp.now(tz="UTC")


def boundary(t):
    return (t - pd.Timedelta(minutes=2)).floor("h")


def signal(state, end):
    candidate, digest = load_candidate(CANDIDATE)
    if digest != CANDIDATE_HASH:
        raise ValueError("candidate changed")
    start = pd.Timestamp(candidate["forward_protocol"]["indicator_warmup_start_utc"])
    frame = fetch_mexc_futures_klines(
        SYMBOL, "1h", start.isoformat(), end.isoformat(), reject_duplicate_timestamps=True
    )
    validate(frame, start, end)
    if state["end"]:
        old = pd.Timestamp(state["end"])
        if end < old or canonical_hash(frame.loc[:old - HOUR]) != state["hash"]:
            raise ValueError("history changed or clock regressed")
    spec = candidate["specification"]
    distance = float(_atr(frame, spec["atr_period"]).iloc[-1]) * spec["hard_stop_atr_multiple"]
    target = float(build_forward_target(frame, candidate).iloc[-1])
    if not math.isfinite(distance) or distance <= 0 or target not in (-1, 0, 1):
        raise ValueError("invalid signal")
    return int(target), distance, canonical_hash(frame)


def market():
    detail = _request_json(BASE + "detail?symbol=" + SYMBOL, timeout=5)["data"]
    if (detail["symbol"], detail["state"], detail["settleCoin"], detail["contractSize"],
            detail["volUnit"], detail["minVol"]) != (SYMBOL, 0, "USDT", 10, 1, 1):
        raise ValueError("unexpected contract specification")
    for attempt in range(3):
        book = _request_json(BASE + "depth/" + SYMBOL + "?limit=5", timeout=5)["data"]
        if now().timestamp() - float(book["timestamp"]) / 1000 <= 2:
            return book
        if attempt < 2:
            time.sleep(0.6)
    raise ValueError("depth older than two seconds after three attempts")


def initial():
    return dict(policy=POLICY, candidate=CANDIDATE_HASH, paper_only=True, end=None,
                target=0, position=None, realized=0.0, halted=False, status="STARTING")


def tick(state, book, t, update=None, pause=False):
    """Apply one observation inside a transaction. No historic fills or queued orders."""
    age = t.timestamp() - float(book["timestamp"]) / 1000
    bid, bvol = map(float, book["bids"][0][:2])
    ask, avol = map(float, book["asks"][0][:2])
    if not (-0.25 <= age <= 2 and 0 < bid < ask and min(bvol, avol) > 0
            and all(map(math.isfinite, (bid, ask, bvol, avol)))):
        raise ValueError("stale or invalid depth")
    if state.get("checked") and t < pd.Timestamp(state["checked"]):
        raise ValueError("clock regressed")
    state.update(checked=t.isoformat(), quote_ms=book["timestamp"], bid=bid, ask=ask)
    pos = state["position"]
    end = boundary(t)
    fresh = False
    if update:
        target, distance, digest = update
        prev = pd.Timestamp(state["end"]) if state["end"] else None
        fresh = (prev is not None and end == prev + HOUR and target != state["target"]
                 and t - end <= pd.Timedelta(minutes=5))
        state.update(end=end.isoformat(), target=target, hash=digest)
    if pos:
        side = pos["side"]
        mark = bid if side == 1 else ask
        fill = mark * (1 - side * SLIP)
        net = pos["units"] * (side * (fill - pos["price"]) - FEE * (pos["price"] + fill))
        state["open_net_estimate"] = net
        if state["realized"] + net <= -HALT_LOSS:
            state["halted"] = True
        if side * (mark - pos["stop"]) <= 0 or state["halted"] or state["target"] != side:
            pos["exit_pending"] = True
        if pos.get("exit_pending"):
            if pos["units"] > (bvol if side == 1 else avol):  # 10% of depth x 10 ENA
                return "EXIT_BLOCKED"
            state.update(position=None, realized=state["realized"] + net, open_net_estimate=0)
            return "EXIT"
        return "HOLD"
    if state["halted"] or pause:
        return "HALTED" if state["halted"] else "PAUSED"
    if not fresh or not target:
        return "FLAT"
    if (ask - bid) / bid > 0.0005:
        return "SKIP_SPREAD"
    price = (ask if target == 1 else bid) * (1 + target * SLIP)
    risk_per_unit = distance + (2 * FEE + SLIP) * (price + distance)
    units = 10 * math.floor(min(LIMIT / price, RISK / risk_per_unit,
                                avol if target == 1 else bvol) / 10)
    stop = price - target * distance
    if units <= 0 or stop <= 0:
        return "SKIP_SIZE"
    state["position"] = dict(side=target, units=units, price=price, stop=stop, entered=t.isoformat())
    exit_estimate = (bid if target == 1 else ask) * (1 - target * SLIP)
    state["open_net_estimate"] = units * (target * (exit_estimate - price) - FEE * (price + exit_estimate))
    return "ENTRY"


def latest(conn):
    row = conn.execute("SELECT payload FROM observations ORDER BY id DESC LIMIT 1").fetchone()
    state = json.loads(row[0]) if row else initial()
    if (state["policy"], state["candidate"], state["paper_only"]) != (POLICY, CANDIDATE_HASH, True):
        raise ValueError("incompatible journal")
    return state


def poll(db):
    with closing(sqlite3.connect(db, timeout=1)) as conn, conn:
        conn.execute("CREATE TABLE IF NOT EXISTS observations(id INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
        conn.execute("BEGIN IMMEDIATE")
        state = latest(conn)
        end = boundary(now())
        update = None
        state.pop("error", None)
        try:
            if state["end"] != end.isoformat():
                try:
                    update = signal(state, end)
                except (ValueError, KeyError, OSError, TypeError, IndexError) as exc:
                    if not state["position"]:
                        raise
                    state["error"] = str(exc)
            book = market()
            t = now()
            if boundary(t) != end:
                raise ValueError("hour changed during poll")
            action = tick(state, book, t, update, db.with_suffix(".pause").exists())
            state["status"] = action
        except (ValueError, KeyError, OSError, TypeError, IndexError) as exc:
            state = latest(conn)
            state.update(status="BLOCKED", error=str(exc))
        state["heartbeat"] = now().isoformat()
        state["equity_estimate"] = CAPITAL + state["realized"] + state.get("open_net_estimate", 0)
        conn.execute("INSERT INTO observations(payload) VALUES (?)", (encode(state),))
        return state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["once", "watch", "status", "pause", "resume"])
    parser.add_argument("--directory", type=Path, default=Path("runtime/ena"))
    args = parser.parse_args()
    args.directory.mkdir(parents=True, exist_ok=True)
    db = args.directory / "paper.sqlite"
    pause = db.with_suffix(".pause")
    if args.command in ("pause", "resume"):
        if args.command == "pause":
            pause.touch()
        else:
            pause.unlink(missing_ok=True)
        print(encode({"paper_only": True, "pause_requested": pause.exists()}))
        return 0
    while True:
        if args.command == "status":
            if not db.exists():
                print(encode({"status": "NOT_STARTED", "paper_only": True}))
                return 2
            with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
                state = latest(conn)
        else:
            state = poll(db)
        stale = not state.get("heartbeat") or not 0 <= (now() - pd.Timestamp(state["heartbeat"])).total_seconds() <= 90
        healthy = not (stale or state.get("error") or state["halted"] or state["status"] == "EXIT_BLOCKED")
        print(encode(dict(state, stale=stale, healthy=healthy, pause_requested=pause.exists())), flush=True)
        if args.command != "watch":
            return 0 if healthy else 2
        time.sleep(15 if state["position"] else 60)


if __name__ == "__main__":
    raise SystemExit(main())
