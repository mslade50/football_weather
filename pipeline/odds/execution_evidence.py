"""Bind portable native evidence to a football line and its published decision."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from bookfeeds_core import evidence as native
from bookfeeds_core.evidence import clock as clock
from bookfeeds_core.evidence import complement as complement
from bookfeeds_core.evidence import decimal as decimal
from bookfeeds_core.evidence import settlement as settlement
from bookfeeds_core.evidence import text as text
from pipeline.contracts import Game, GameLine

VERSION = 1


def kalshi_evidence(event: dict, market: dict, envelope: dict, side: str) -> native.ExecutionEvidence:
    return native.kalshi_evidence(
        event, market, envelope, yes=side == "over",
        rounding_source="pipeline.odds.kalshi_fees.effective_price",
    )


def novig_evidence(event: dict, market: dict, outcome: dict, book: dict, *, observed_at: Any,
                   source: str) -> native.ExecutionEvidence:
    return native.novig_evidence(
        event, market, outcome, book, observed_at=observed_at, source=source,
        rounding_source="site/worker/execution-preview.js:novig_5dp_half_up",
    )


def polymarket_evidence(event: dict, market: dict, side: dict, observed_at: Any) -> native.ExecutionEvidence:
    return native.polymarket_evidence(
        event, market, side, observed_at,
        rounding_source="site/worker/execution-preview.js:polymarket_us_cent_half_even",
    )


def publish_evidence(row: GameLine, game: Game, process: dict) -> dict:
    evidence = deepcopy(row.execution_evidence)
    evidence.update(schema_version=VERSION,
                    binding={"game_id": game.game_id, "sport": game.sport, "home_team_id": game.home_id,
                             "away_team_id": game.away_id, "kickoff_utc": game.kickoff_utc.isoformat(),
                             "market": row.market, "period": "full-game", "line": str(row.line),
                             "selected_side": row.side, "source_id": row.source_id,
                             "source": "pipeline.odds.merge.canonicalize"})
    signal = (process.get("eligible") is True and process.get("discovery_state") == "signal"
              and row.side == "under")
    evidence["eligibility"] = {"current_signal": signal,
                               "reason": "current_process_under_signal" if signal else
                               "model_signal_is_under_only" if row.side != "under" else "process_is_not_current_signal",
                               "discovery_state": process.get("discovery_state"),
                               "process_reasons": list(process.get("discovery_reasons") or []),
                               "evaluated_at": process.get("evaluated_at"), "source": "GameCard.process"}
    # Missing fields stay null and carry a machine-readable path/reason.
    defaults = {"identity": ("event_id", "market_id", "outcome_id", "native_side"),
                "native_quote": ("native_price", "selected_side_ask", "native_quantity", "observed_at"),
                "fee": ("coefficient", "rounding_rule", "rounding_micros"),
                "settlement": ("rules", "rules_url", "rules_sha256", "rules_url_sha256")}
    missing = {}
    if row.source_id is None:
        missing["binding.source_id"] = "legacy_line_without_native_identity"
    for section, fields in defaults.items():
        block = evidence.setdefault(section, {})
        for name in fields:
            if block.setdefault(name, None) is None:
                missing[f"{section}.{name}"] = "not_available_in_collected_catalog"
    for name in ("push", "void", "overtime", "postponement"):
        term = evidence["settlement"].setdefault("treatments", {}).setdefault(name, {
            "value": None, "source": None, "reason": "not_explicit_in_collected_rules"})
        if term["value"] is None:
            missing[f"settlement.treatments.{name}"] = term["reason"]
    evidence["settlement"].setdefault("settlement_verified", False)
    evidence["settlement"].setdefault("reason", "no_collected_settlement_evidence")
    if not row.execution_evidence:
        missing["evidence"] = "legacy_or_retained_line_without_native_evidence"
    if row.book in ("kalshi", "polymarket_us"):
        missing["native_quote.native_quantity"] = "collected_catalog_has_no_orderbook_size"
    if evidence["fee"].get("account_verified") is not True:
        missing["fee.account_verified"] = "collector_does_not_fetch_account_fee_overrides"
    for section in ("identity", "native_quote", "fee"):
        for name, value in evidence[section].items():
            if value is None:
                missing.setdefault(f"{section}.{name}", "not_available_in_collected_catalog")
    evidence["missing"] = missing
    return evidence
