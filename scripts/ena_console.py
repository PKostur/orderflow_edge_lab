"""Loopback-only controls and reporting for the ENA forward simulator."""
import argparse
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import secrets
import sqlite3

import ena_service as bot


def snapshot(db, t):
    events, curve, alerts = [], [], []
    peak = bot.CAPITAL
    worst = 0
    count = 0
    gaps = []
    previous_mark = None
    last = None
    if db.exists():
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
            for (raw,) in conn.execute("SELECT payload FROM observations ORDER BY id"):
                row = json.loads(raw)
                if (row["policy"], row["candidate"], row["paper_only"]) != (bot.POLICY, bot.CANDIDATE_HASH, True):
                    raise ValueError("Wrong journal")
                equity = row["equity_estimate"]
                if not math.isfinite(equity):
                    raise ValueError("Invalid equity")
                peak = max(peak, equity)
                worst = max(worst, (peak - equity) / peak)
                when = row["heartbeat"]
                action = row["status"]
                if action != "BLOCKED":
                    if previous_mark:
                        elapsed = (bot.pd.Timestamp(when) - bot.pd.Timestamp(previous_mark)).total_seconds()
                        if elapsed > 90:
                            gaps.append(dict(start=previous_mark, end=when, seconds=round(elapsed)))
                    previous_mark = when
                    curve.append([when, equity])
                if action in ("ENTRY", "EXIT"):
                    pos = row["position"] if action == "ENTRY" else last["position"]
                    net = None
                    price = pos["price"]
                    if action == "EXIT":
                        count += 1
                        net = row["realized"] - last["realized"]
                        mark = row["bid"] if pos["side"] == 1 else row["ask"]
                        price = mark * (1 - pos["side"] * bot.SLIP)
                    events.append([when, action, pos["side"], pos["units"], price, net])
                last = row
    if not last:
        alerts.append("Waiting for the first paper observation.")
    else:
        age = (t - bot.pd.Timestamp(last["heartbeat"])).total_seconds()
        if not 0 <= age <= 90:
            alerts.append("Heartbeat stale or clock out of sync. Check the paper service.")
        if last.get("error"):
            alerts.append("Market data blocked. " + last["error"][:220])
        if last["halted"]:
            alerts.append("Loss limit reached. New entries are locked.")
        if last["status"] == "EXIT_BLOCKED" or (last["position"] or {}).get("exit_pending"):
            alerts.append("Exit pending. The position is still exposed.")
    return dict(gap_count=len(gaps), latest_gap=gaps[-1] if gaps else None, state=last, alerts=alerts, paused=db.with_suffix(".pause").exists(),
                curve=curve[-1440:], events=events[-50:][::-1], completed=count,
                drawdown=worst, capital=bot.CAPITAL, limit=bot.LIMIT, risk=bot.RISK, halt=bot.HALT_LOSS)


def server(directory, port):
    db = directory / "paper.sqlite"
    token = secrets.token_urlsafe(32)
    page = Path(__file__).with_name("ena_console.html").read_bytes()

    class Console(BaseHTTPRequestHandler):
        def reply(self, status, data=b"", mime="application/json"):
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def allowed(self):
            return self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"

        def do_GET(self):
            if not self.allowed():
                return self.reply(403)
            if self.path == "/":
                return self.reply(200, page, "text/html; charset=utf-8")
            if self.path != "/state":
                return self.reply(404)
            try:
                payload = bot.encode(dict(snapshot(db, bot.now()), token=token))
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
                return self.reply(503)
            self.reply(200, payload.encode())

        def do_POST(self):
            if (not self.allowed() or self.headers.get("Origin") != "http://" + self.headers["Host"]
                    or self.headers.get("X-Console") != token):
                return self.reply(403)
            pause = db.with_suffix(".pause")
            try:
                if self.path == "/pause":
                    pause.touch()
                elif self.path == "/resume":
                    pause.unlink(missing_ok=True)
                else:
                    return self.reply(404)
            except OSError:
                return self.reply(503)
            self.reply(204)

    return ThreadingHTTPServer(("127.0.0.1", port), Console)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=Path("runtime/ena"))
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    args.directory.mkdir(parents=True, exist_ok=True)
    with server(args.directory, args.port) as http:
        print(f"http://127.0.0.1:{http.server_port}", flush=True)
        http.serve_forever()
