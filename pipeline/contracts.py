"""Frozen dataclass contracts (ARCHITECTURE §4.2).

pydantic is not installed in this environment, so these are stdlib
``dataclasses`` with ``frozen=True``. Validation that pydantic would have done
lives in ``__post_init__`` for the few invariants that matter downstream
(sport / market / side vocabularies, probability bounds).
"""

from __future__ import annotations

import logging
import math
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from typing import Any, Optional

from pipeline.scrape_outcomes import ScrapeOutcome
from utils.game_status import GameStatus, normalize_status

SPORTS = ("nfl", "cfb")
CONSENSUS_BOOK = "consensus"
MARKETS = ("ml", "spread", "total")
SIDES = ("home", "away", "over", "under")
ROOF_STATES = ("outdoors", "dome", "closed", "open")
TIERS = ("strong", "edge", "watch", "none")
SEVERITIES = ("info", "warn", "error")


def _check_in(value: Any, allowed: tuple, label: str) -> None:
    if value not in allowed:
        raise ValueError(f"{label}={value!r} not in {allowed}")


def make_game_id(sport: str, season: int, week: int, away_id: str, home_id: str) -> str:
    return f"{sport}:{season}:{week}:{away_id}@{home_id}"


def odds_key(game_id: str, market: str, side: str, book: str) -> str:
    return f"{game_id}|{market}|{side}|{book}"


class _AsDict:
    def to_dict(self) -> dict[str, Any]:
        return asdict(self)  # type: ignore[call-overload]

    @classmethod
    def field_names(cls) -> list[str]:
        return [f.name for f in fields(cls)]  # type: ignore[arg-type]


@dataclass(frozen=True)
class Game(_AsDict):
    game_id: str
    sport: str
    season: int
    week: int
    kickoff_utc: datetime
    kickoff_local: datetime
    tz: str
    home_id: str
    away_id: str
    stadium_id: Optional[str]
    neutral: bool = False
    roof_state: Optional[str] = None
    status: str = "scheduled"
    source: str = ""
    venue_name: Optional[str] = None
    venue_source_id: Optional[str] = None
    venue_resolution: Optional[str] = None
    status_code: GameStatus = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, 'status_code', normalize_status(self.status))
        _check_in(self.sport, SPORTS, "sport")
        if self.roof_state is not None:
            _check_in(self.roof_state, ROOF_STATES, "roof_state")
        if not self.game_id:
            raise ValueError("game_id required")

    @property
    def month(self) -> int:
        return self.kickoff_local.month


@dataclass(frozen=True)
class Stadium(_AsDict):
    stadium_id: str
    name: str
    lat: float
    lon: float
    aliases: list[str] = field(default_factory=list)
    city: Optional[str] = None
    state: Optional[str] = None
    country: Optional[str] = None
    elevation_m: Optional[float] = None
    timezone: Optional[str] = None
    orientation_deg: Optional[float] = None
    orientation_bucket: Optional[str] = None
    orientation_src: Optional[str] = None
    roof_type: Optional[str] = None
    surface: Optional[str] = None
    capacity: Optional[int] = None
    year_built: Optional[int] = None
    avg_wind_static: Optional[float] = None
    wind_vol_static: Optional[str] = None
    wind_impact_static: Optional[str] = None
    weakest_wind_effect: Optional[str] = None
    avg_wind_by_month: dict[str, float] = field(default_factory=dict)
    avg_temp_f: Optional[float] = None
    wikidata_qid: Optional[str] = None
    osm_way_id: Optional[str] = None
    cfbd_venue_id: Optional[str] = None
    espn_venue_id: Optional[str] = None
    nflverse_stadium_id: Optional[str] = None
    needs_review: bool = False

    def __post_init__(self) -> None:
        if not (-90.0 <= self.lat <= 90.0) or not (-180.0 <= self.lon <= 180.0):
            raise ValueError(f"bad coordinates for {self.stadium_id}: {self.lat},{self.lon}")

    @property
    def is_dome(self) -> bool:
        return self.roof_type == "dome"


@dataclass(frozen=True)
class Team(_AsDict):
    team_id: str
    sport: str
    name: str
    short: Optional[str] = None
    home_stadium_id: Optional[str] = None
    avg_temp_f: Optional[float] = None
    conference: Optional[str] = None
    aliases: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        _check_in(self.sport, SPORTS, "sport")


@dataclass(frozen=True)
class WeatherPoint(_AsDict):
    """One hourly sample inside the game window."""

    t: datetime
    temp: Optional[float] = None
    wind: Optional[float] = None
    gust: Optional[float] = None
    dir: Optional[float] = None
    precip: Optional[float] = None
    pop: Optional[float] = None
    p10: Optional[float] = None
    p90: Optional[float] = None


@dataclass(frozen=True)
class WeatherForecast(_AsDict):
    game_id: str
    source: str
    run_time: Optional[datetime] = None
    lead_hours: Optional[float] = None
    temp_fg: Optional[float] = None
    wind_fg: Optional[float] = None
    gust_fg: Optional[float] = None
    wind_dir_1h: Optional[str] = None
    wind_dir_2h: Optional[str] = None
    wind_dir_fg: Optional[str] = None
    wind_dir_deg: Optional[float] = None
    rain_fg_mm: Optional[float] = None
    precip_prob: Optional[float] = None
    wind_vol_fc: Optional[float] = None
    wind_p10: Optional[float] = None
    wind_p50: Optional[float] = None
    wind_p90: Optional[float] = None
    cross_mph: Optional[float] = None
    head_mph: Optional[float] = None
    model_disagreement: Optional[float] = None
    # share of ensemble members with >0.1 mm over the game window (weather/merge.py
    # ensemble_stats); None without an ensemble. Feeds v2 rain and the card's weather block.
    precip_prob_ens: Optional[float] = None
    roof_state: Optional[str] = None
    hourly: list[WeatherPoint] = field(default_factory=list)
    # Climatology shrinkage (weather/climatology_blend.py): wind_fg/temp_fg/gust_fg/precip_prob
    # above are the BLENDED values; the raw window means, the wind weight w(lead) and the
    # stadium's climatological cell means ride along for display / fitting.
    wind_fg_raw: Optional[float] = None
    temp_fg_raw: Optional[float] = None
    blend_w: Optional[float] = None
    climo_wind: Optional[float] = None
    climo_temp: Optional[float] = None
    point_stage: Optional[str] = None
    point_source_updated_at: dict[str, str] = field(default_factory=dict)
    point_aged: bool = False
    retained: bool = False
    retained_from: Optional[str] = None
    retained_reason: Optional[str] = None
    ensemble_status: Optional[str] = None
    ensemble_eligible: Optional[bool] = None
    ensemble_screen_reasons: list[str] = field(default_factory=list)
    ensemble_models: list[str] = field(default_factory=list)
    ensemble_members: int = 0
    ensemble_fetched_at: dict[str, str] = field(default_factory=dict)
    ensemble_source_versions: dict[str, Any] = field(default_factory=dict)
    ensemble_cached_sources: list[str] = field(default_factory=list)
    ensemble_aged_sources: list[str] = field(default_factory=list)
    ensemble_unverified_sources: list[str] = field(default_factory=list)
    ensemble_verification_errors: dict[str, str] = field(default_factory=dict)
    # Per-model game windows and the process-screen forecast (docs/PROCESS_SPEC.md).
    # wind_fg / temp_fg / rain_fg_mm stay the stitched values v1 impact consumes.
    model_windows: dict[str, Any] = field(default_factory=dict)
    signal_source: Optional[str] = None
    signal_temp_f: Optional[float] = None
    signal_wind_mph: Optional[float] = None
    signal_rain_mm: Optional[float] = None
    signal_wind_dir_deg: Optional[float] = None
    ecmwf_apart: bool = False
    ecmwf_apart_fields: tuple[str, ...] = ()
    # ``open-meteo`` or ``ecmwf-opendata`` when ECMWF fields were filled this run.
    ecmwf_source: Optional[str] = None
    # Paper-only raw IFS samples; never consumed by pricing, signals or alerts.
    paper_ifs: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.roof_state is not None:
            _check_in(self.roof_state, ROOF_STATES, "roof_state")


# Alias used in some docs/prompts.
Forecast = WeatherForecast


@dataclass(frozen=True)
class GameLine(_AsDict):
    sport: str
    game_id: str
    book: str
    market: str
    side: str
    odds: Optional[int]  # None only for book='consensus' pseudo-rows (no price)
    line: Optional[float] = None
    prob_raw: Optional[float] = None
    is_main: bool = True
    source_id: Optional[str] = None
    scraped_at: Optional[datetime] = None
    run_id: Optional[str] = None
    # Typed native outcomes retained for mapping and public depth.
    outcome_ids: dict[str, str] = field(default_factory=dict)
    # Retain upstream observation time and provider expiry across publications.
    source_updated_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None
    # Provider action deadline: after this instant a price is reference-only
    # and cannot price edges, alerts, entries, or CLV. Published displays keep
    # the original quote and clocks. BetCris is always a pricing reference.
    actionable_until: Optional[datetime] = None
    # Only explicit provider original-line evidence, never first-seen/created-time inference.
    opening_line: Optional[float] = None
    opening_odds: Optional[int] = None
    opened_at: Optional[datetime] = None
    opening_source: Optional[str] = None
    # Read-only native catalog evidence; carried unchanged through canonicalization.
    execution_evidence: dict[str, Any] = field(default_factory=dict)
    # Exact break-even price when the displayed American quote is rounded or gross.
    cost_prob: Optional[float] = None

    def __post_init__(self) -> None:
        _check_in(self.sport, SPORTS, "sport")
        _check_in(self.market, MARKETS, "market")
        _check_in(self.side, SIDES, "side")
        allowed = ("over", "under") if self.market == "total" else ("home", "away")
        if self.side not in allowed:
            raise ValueError(f"side={self.side!r} invalid for market {self.market}")
        if self.odds is None:
            if self.book != CONSENSUS_BOOK:
                raise ValueError("odds required (None only for consensus pseudo-rows)")
        elif (isinstance(self.odds, bool) or not isinstance(self.odds, (int, float))
              or not math.isfinite(self.odds) or abs(self.odds) < 100):
            raise ValueError(f"odds must be finite with |odds|>=100, got {self.odds!r}")
        if self.line is not None and (isinstance(self.line, bool) or not isinstance(self.line, (int, float))
                                      or not math.isfinite(self.line)):
            raise ValueError(f"line must be finite, got {self.line!r}")
        if self.market == "ml" and self.line is not None:
            raise ValueError("moneyline has no line")
        if self.market != "ml" and self.line is None:
            raise ValueError(f"{self.market} requires a line")
        if self.prob_raw is not None and not (0.0 < self.prob_raw < 1.0):
            raise ValueError(f"prob_raw must be in (0,1), got {self.prob_raw}")
        if self.cost_prob is not None and not (0.0 < self.cost_prob < 1.0):
            raise ValueError(f"cost_prob must be in (0,1), got {self.cost_prob}")

    @property
    def key(self) -> str:
        return odds_key(self.game_id, self.market, self.side, self.book)

    def reference_only(self, now: datetime) -> bool:
        """True when the provider's own TTL has passed. Missing clocks fail open
        for every book that does not set ``actionable_until``."""
        until = self.actionable_until
        if until is None:
            return False
        if until.tzinfo is None or now.tzinfo is None:
            return True
        return now > until


def actionable_lines(lines: Iterable[GameLine], now: datetime) -> list[GameLine]:
    """Lines allowed to move consensus, edges, openers, history, and CLV."""
    return [ln for ln in lines if not ln.reference_only(now)]


_log = logging.getLogger(__name__)
LINE_DROPS: dict[str, int] = {}


def game_line(**kwargs: Any) -> Optional[GameLine]:
    """Build a GameLine, returning None (and counting the drop) when invalid.

    Parsers use this so one malformed row never crashes a whole book.
    """
    try:
        return GameLine(**kwargs)
    except (ValueError, TypeError) as exc:
        book = str(kwargs.get("book"))
        LINE_DROPS[book] = LINE_DROPS.get(book, 0) + 1
        _log.warning("dropped invalid %s line %s/%s/%s: %s", book, kwargs.get("game_id"),
                     kwargs.get("market"), kwargs.get("side"), exc)
        return None


@dataclass(frozen=True)
class Edge(_AsDict):
    game_id: str
    book: str
    market: str
    side: str
    line: Optional[float]
    odds: int
    fair_line: Optional[float]
    fair_prob: Optional[float]
    vigfree_prob: Optional[float]
    edge_pts: Optional[float]
    edge_prob: Optional[float]
    confidence: float
    tier: str
    model_version: str = "v1"
    ref_book: Optional[str] = None
    n_books: int = 0

    def __post_init__(self) -> None:
        _check_in(self.market, MARKETS, "market")
        _check_in(self.side, SIDES, "side")
        _check_in(self.tier, TIERS, "tier")
        if not (0.0 <= self.confidence <= 1.0):
            raise ValueError(f"confidence out of range: {self.confidence}")


@dataclass(frozen=True)
class Degradation(_AsDict):
    component: str
    reason: str
    severity: str = "warn"
    run_id: Optional[str] = None
    ts: Optional[datetime] = None
    outcome_code: Optional[ScrapeOutcome] = None
    empty_book: bool = False

    def __post_init__(self) -> None:
        _check_in(self.severity, SEVERITIES, "severity")


@dataclass(frozen=True)
class RunMeta(_AsDict):
    run_id: str
    sport: str
    season: Optional[int] = None
    week: Optional[int] = None
    git_sha: Optional[str] = None
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    stage_timings: dict[str, float] = field(default_factory=dict)
    counts: dict[str, dict[str, int]] = field(default_factory=dict)
    baseline: dict[str, Any] = field(default_factory=dict)
    degradations: list[Degradation] = field(default_factory=list)
    unresolved_names: list[str] = field(default_factory=list)
    next_run_eta: Optional[datetime] = None


__all__ = [
    "SPORTS",
    "MARKETS",
    "SIDES",
    "ROOF_STATES",
    "TIERS",
    "SEVERITIES",
    "make_game_id",
    "odds_key",
    "actionable_lines",
    "game_line",
    "Game",
    "Stadium",
    "Team",
    "WeatherPoint",
    "WeatherForecast",
    "Forecast",
    "GameLine",
    "Edge",
    "Degradation",
    "RunMeta",
]
