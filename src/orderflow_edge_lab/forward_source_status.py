"""Write failure evidence without emitting a partial strategy report."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from orderflow_edge_lab.mexc_history import MexcHistoryCoverageError

_DASH_DELISTED_AT = datetime(2026, 11, 13, 10, tzinfo=timezone.utc)
_DASH_NOTICE = (
    "https://www.mexc.com/announcements/article/"
    "delisting-of-xmr-and-dash-usdt-m-perpetual-futures-pairs-nov-13-2026-10-17827791539677"
)


def write_candle_blocker(
    output: Path, config: Mapping[str, Any], error: MexcHistoryCoverageError, *, as_of_utc: str
) -> int:
    result = {
        "schema_version": 1,
        "watch_id": config["watch_id"],
        "as_of_utc": as_of_utc,
        "prospective_start_utc": config["prospective_start_utc"],
        "status": "BLOCKED_SOURCE_COVERAGE",
        "source": config["source"]["venue"],
        "warmup_start_utc": config["source"]["warmup_start_utc"],
        "symbol": error.symbol,
        "interval": error.interval,
        "candle_count": error.candle_count,
        "forward_scored": False,
        "error": str(error),
    }
    return _write_blocker(output, result)


def block_if_dash_delisted(output: Path, config: Mapping[str, Any], *, as_of: datetime) -> int | None:
    """Stop these fixed books at a confirmed source event absent a frozen settlement rule."""
    if config["source"]["venue"] != "MEXC Futures" or "DASH_USDT" not in config["groups"]["crypto"]:
        return None
    if as_of < _DASH_DELISTED_AT:
        return None
    return _write_blocker(output, {
        "schema_version": 1,
        "watch_id": config["watch_id"],
        "as_of_utc": as_of.isoformat(),
        "prospective_start_utc": config["prospective_start_utc"],
        "status": "BLOCKED_SOURCE_DELISTED",
        "source": config["source"]["venue"],
        "symbol": "DASH_USDT",
        "interval": config["source"]["interval"],
        "delisted_at_utc": _DASH_DELISTED_AT.isoformat(),
        "source_notice_url": _DASH_NOTICE,
        "forward_scored": False,
        "error": "A required frozen MEXC perpetual was delisted; no delisting settlement rule is registered.",
    })


def _write_blocker(output: Path, result: Mapping[str, Any]) -> int:
    blocked = output.with_suffix(".data-blocked.json")
    blocked.parent.mkdir(parents=True, exist_ok=True)
    blocked.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(result))
    return 2
