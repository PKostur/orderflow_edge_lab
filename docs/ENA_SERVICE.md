# ENA forward simulator

This prototype observes MEXC public ENA_USDT hourly signals and models one
position using current depth. It has no exchange account or order interface.
Run from the checkout with Python 3.12 and the research dependencies installed.

```sh
python -m pip install -c requirements/constraints.txt -e '.[research]'
python scripts/ena_service.py once
python scripts/ena_service.py status
python scripts/ena_supervisor.py
```

The Linux supervisor runs both the watcher and dashboard. For a standalone
watcher on other platforms use `python scripts/ena_service.py watch`.
Use a second terminal for controls. All commands accept the same optional
`--directory` argument (default `runtime/ena`). Keep one writer per directory.
Use a new directory for a new experiment. Back up the entire directory while
stopped. The journal includes observations, errors, positions and modeled fills.

```sh
python scripts/ena_service.py pause
python scripts/ena_service.py status
python scripts/ena_service.py resume
```

Pause blocks entries at the next check and continues exit monitoring. Stopping
the process stops all monitoring. Restart with the same directory. Check
`position`, `halted`, `error` and `heartbeat` before resuming. Status exits 2 for
missing state, a heartbeat older than 90 seconds, blocked data, an unfilled
exit or a loss halt. The heartbeat records a poll, not proof of process liveness.
A blocked observation can contain the last known quote and position.
A loss halt persists across restarts. Investigate it before any new experiment.

For a Linux user service, place the checkout in ~/orderflow_edge_lab with
the research environment installed in .venv. The [systemd unit](../deploy/ena-paper.service)
uses a separate state directory and restarts on process failure. From the checkout:

```sh
mkdir -p ~/.config/systemd/user
cp deploy/ena-paper.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now ena-paper.service
.venv/bin/python scripts/ena_service.py status --directory "${XDG_STATE_HOME:-$HOME/.local/state}/ena-paper"
systemctl --user disable --now ena-paper.service
```

The last command stops the service. Use the same state directory for pause
and resume. Continuous operation after logout depends on the host's user
manager and lingering settings. No host installation or alert routing is enabled.

## Simulation policy v1

The frozen ENA indicator function supplies direction. This experiment changes
execution timing, so the existing hourly backtest results do not apply.
Start flat. Only a changed target on a consecutive hour observed 2–5 minutes
after close can open a position. Missed signals and a same-poll reversal after
an exit are skipped. Recheck source history on each new hour. The simulation
requests depth every 60 seconds flat or 15 seconds invested, plus request time.
A new hour can require a longer historical refresh. A failed candle refresh
still permits stop processing when fresh quotes are available.

Assume 10,000 USDT, at most 100 USDT entry notional, 5 USDT planned stop risk,
a 50 USDT cumulative loss halt, 10 bps per side and 3 bps adverse slippage per
side. Size down to whole contracts of 10 ENA and cap fills at 10% of the best
level. Entries require at most 5 bps spread. Exit at the next eligible quote
on target change, stop breach or loss halt. Thin depth leaves the exit pending.
These are provisional simulation settings. Polling, gaps and missing quotes can
lead to losses beyond the planned amount. Funding, partial fills, exchange
latency, margin and liquidation are unmodeled. Equity estimates deduct both
fees on open positions at the last simulated exit quote.

## Before live execution

1. Preserve this forward journal separately from historical research. Measure
   missed signals, quote age, stop overshoot and downtime over independent
   sessions. Compare against the frozen shadow with matched timestamps.
2. Verify account-specific fees, funding, contract rules and executable sizes.
   Validate the strategy independently through the repository's existing
   holdout, trial accounting, risk and promotion gates.
3. Exercise duplicate, partial, rejected and uncertain fills, account and
   position reconciliation, exchange-native protection, independent monitoring
   and emergency shutdown in a sandbox. The present polling loop cannot
   protect a real position during downtime.
4. Require separate approval of venue, capital, risk limits and live activation.

## Local paper desk

The supervisor starts the dashboard automatically. With a standalone watcher, launch the dashboard separately.

```sh
python scripts/ena_console.py
```

Open http://127.0.0.1:8765 on the same machine. For a standalone dashboard reading the user service journal, pass
`--directory "${XDG_STATE_HOME:-$HOME/.local/state}/ena-paper"` to the console.
Use a trusted single-user host. The server binds to loopback and checks the
host, browser origin and session token for controls. Local processes on the
computer can operate the console. Do not expose it through a public proxy.

The desk refreshes every five seconds. It shows the last 1,440 valid equity
marks, the last 50 fills and lifetime realized P&L, maximum observed drawdown
and completed trade count. Equity is marked at the modeled exit price after
fees. Earlier journals can contain unmarked entry ticks. Drawdown only reflects
recorded observations. The desk reads the whole journal each refresh, so long
deployments will need incremental reads. Times are UTC.

Alerts appear in the open browser for stale heartbeats, data errors, pending
exits and a latched loss halt. No messages leave the host. A pause is a
request to block entries on the next poll. Resume never clears a loss halt.
The service retries old depth snapshots twice before reporting a blocked
poll, preserving the two-second quote age limit.

## Recovery and continuity

The supervisor takes a per-directory Linux lock, checks its children every
five seconds and retries an exited child after ten seconds. A watcher that
has run for over 120 seconds without a recent heartbeat is restarted. A
blocked market poll still writes a heartbeat. Repeated bad data triggers a
health alert and keeps the entry checks in force. Health changes and process
restarts are recorded in stdout. Use `journalctl --user -u ena-paper.service`
for the installed service. The local dashboard reports the latest gap over
90 seconds between valid observations, including gaps across process restarts.
Do not count missing periods as continuous observation.

The first available journal each UTC day is copied through SQLite's backup
API, integrity checked, then renamed into place. The seven latest daily
copies are kept alongside the journal. These local snapshots share the host's
failure domain. Copy them to separate storage for disaster recovery. To
recover, stop the service, preserve the original directory, and inspect a
copy of a selected snapshot as paper.sqlite in a new directory. Check for
missing activity and position differences before starting a new session.
Never run a second standalone watcher against the same directory.

The supervisor needs an active host. For continuous Linux operation, use
the user service described above and verify `loginctl show-user "$USER" -p Linger`
and a successful restart after logout and reboot. The sample service listens
only on the host's loopback interface. This project has no public dashboard
or automatic external message delivery.
