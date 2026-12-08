# ENA paper bot

Run from the repository root with Python 3.10+ and the research runtime installed:

```sh
python -m pip install -e ".[research]"
mkdir -p artifacts/ena_paper_bot
python scripts/ena_paper_bot.py --db artifacts/ena_paper_bot/journal.sqlite --pause-file artifacts/ena_paper_bot/PAUSE --watch
```

Omit `--watch` to poll once. The runner uses public MEXC Futures ENA_USDT 1h candles, requires the complete closed-hour history from the frozen warmup start, and waits two minutes at the hourly boundary. It uses the unchanged frozen strategy and its modeled fills/costs, not observed exchange fills or exchange funding/slippage. No API credentials, order transmission, account integration, or leverage setting exist.

The SQLite journal atomically commits the source cursor, paper position and modeled fills. Duplicate polls and restarts do not duplicate fills. Gaps, candles revised after being recorded, invalid bars, timestamp rewinds and inconsistent historical fills block further journal advancement. Correct the data issue before restarting; don't delete a journal to hide it. `--watch` retries blocked polls with a two-minute delay.

Create the configured `PAUSE` file to stop journal advancement and exit the process. This pauses the runner, not the research simulation: removing it and restarting can record modeled activity over the missed period. Use the same journal to resume, and back it up separately. A new journal labels historical fills `bootstrap`; fills before the latest bar when recovering a gap are labeled `catchup`. Even `observed_bar` entries are modeled from completed hourly candles, not contemporaneous executable prices. Offline `--csv <archive> --as-of <UTC>` runs require a separate journal and tag every fill `replay`. Bootstrap, catch-up, and replay rows are not new prospective evidence; this runner never writes to the original shadow workflow's artifacts.
