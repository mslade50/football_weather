"""Novig parser: scrubbed live fixtures (captured 2026-08-23) -> expected GameLine rows."""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path

import pytest

from pipeline.contracts import GameLine
from pipeline.odds.parsers.novig import parse, prob_to_american, provisional_game_id

FIX = Path(__file__).parent / "fixtures" / "raw" / "novig"


def _load(sport: str) -> dict:
    return json.loads((FIX / f"{sport}.json").read_text(encoding="utf-8"))


def _by(rows: list[GameLine], game_id: str, market: str, side: str, main: bool = True) -> GameLine:
    hits = [r for r in rows if r.game_id == game_id and r.market == market and r.side == side and r.is_main == main]
    assert len(hits) == 1, f"{len(hits)} rows for {game_id} {market} {side} main={main}"
    return hits[0]


@pytest.fixture(scope="module")
def nfl_rows() -> list[GameLine]:
    return parse(_load("nfl"), "nfl")


@pytest.fixture(scope="module")
def cfb_rows() -> list[GameLine]:
    return parse(_load("cfb"), "cfb")


def test_prob_to_american() -> None:
    assert prob_to_american(0.5) == -100
    assert prob_to_american(0.63) == -170
    assert prob_to_american(0.415) == 141
    assert prob_to_american(0.98) == -4900
    assert prob_to_american(0.0) == 0
    assert prob_to_american(1.0) == 0


def test_fixture_sizes() -> None:
    assert len(_load("nfl")["data"]["event"]) <= 20
    assert len(_load("cfb")["data"]["event"]) <= 20


def test_nfl_counts(nfl_rows: list[GameLine]) -> None:
    assert len(nfl_rows) == 192
    assert len({r.game_id for r in nfl_rows}) == 19
    assert sum(r.is_main for r in nfl_rows) == 102
    assert all(r.book == "novig" and r.sport == "nfl" for r in nfl_rows)
    assert all(r.prob_raw is not None and 0 < r.prob_raw < 1 for r in nfl_rows)


def test_nfl_falcons_steelers_main_lines(nfl_rows: list[GameLine]) -> None:
    gid = provisional_game_id("nfl", datetime(2026, 9, 13, 17, 0, tzinfo=timezone.utc), "Atlanta Falcons", "Pittsburgh Steelers")
    assert gid == "nfl:raw:2026-09-13T17:00:Atlanta Falcons@Pittsburgh Steelers"

    ml_away = _by(nfl_rows, gid, "ml", "away")
    assert (ml_away.odds, ml_away.prob_raw, ml_away.line) == (141, 0.415, None)  # plus-price
    ml_home = _by(nfl_rows, gid, "ml", "home")
    assert (ml_home.odds, ml_home.prob_raw) == (-170, 0.63)

    sp_home = _by(nfl_rows, gid, "spread", "home")
    sp_away = _by(nfl_rows, gid, "spread", "away")
    assert (sp_home.line, sp_home.odds, sp_home.prob_raw) == (-3.5, -125, 0.555)
    assert (sp_away.line, sp_away.odds, sp_away.prob_raw) == (3.5, -125, 0.555)

    over = _by(nfl_rows, gid, "total", "over")
    under = _by(nfl_rows, gid, "total", "under")
    assert (over.line, over.odds, over.prob_raw) == (41.5, -120, 0.545)
    assert (under.line, under.odds, under.prob_raw) == (41.5, -102, 0.505)

    assert sp_home.source_id == "019fed1f-55fc-74a3-8b65-677f965d86fd:019fed1f-567a-7902-a1ab-69a07289e11f"


def test_spread_strike_is_home_relative(nfl_rows: list[GameLine]) -> None:
    raw = _load("nfl")
    ev = raw["data"]["event"][0]
    strike = next(m["strike"] for m in ev["markets"] if m["type"] == "SPREAD" and m["is_consensus"])
    assert strike == -3.5
    gid = "nfl:raw:2026-09-13T17:00:Atlanta Falcons@Pittsburgh Steelers"
    assert _by(nfl_rows, gid, "spread", "home").line == strike
    assert _by(nfl_rows, gid, "spread", "away").line == -strike


def test_alternates_are_not_main(nfl_rows: list[GameLine]) -> None:
    alts = [r for r in nfl_rows if not r.is_main]
    assert alts, "fixture should retain alternate lines"
    assert all(r.market in ("spread", "total") for r in alts)
    assert all(r.line is not None for r in alts)


def test_null_available_is_skipped() -> None:
    payload = {"data": {"event": [{
        "id": "e1", "league": "NFL", "scheduled_start": "2026-09-13T17:00:00+00:00",
        "game": {"homeTeam": {"name": "H"}, "awayTeam": {"name": "A"}},
        "markets": [{"id": "m1", "type": "TOTAL", "strike": 44.5, "is_consensus": True, "outcomes": [
            {"index": 0, "type": "Over", "available": None, "last": 0.5},
            {"index": 1, "type": "Under", "available": 0.52, "last": 0.5},
        ]}],
    }]}}
    rows = parse(payload, "nfl")
    assert [(r.side, r.line, r.odds) for r in rows] == [("under", 44.5, -108)]


def test_league_filter_and_missing_game() -> None:
    payload = {"data": {"event": [
        {"id": "x", "league": "NCAAF", "game": {"homeTeam": {"name": "H"}, "awayTeam": {"name": "A"}}, "markets": []},
        {"id": "y", "league": "NFL", "game": None, "markets": []},
    ]}}
    assert parse(payload, "nfl") == []
    assert parse({"data": {}}, "cfb") == []


def test_cfb_counts(cfb_rows: list[GameLine]) -> None:
    assert len(cfb_rows) == 141
    assert len({r.game_id for r in cfb_rows}) == 20
    assert sum(r.is_main for r in cfb_rows) == 86
    assert sum(1 for r in cfb_rows if r.is_main and r.odds > 0) == 23


def test_cfb_neutral_site_notre_dame_wisconsin(cfb_rows: list[GameLine]) -> None:
    # Played at Lambeau Field; Novig lists Wisconsin as home. Parser keeps book's home/away as-is
    # (merge layer handles the neutral flip against the schedule).
    gid = "cfb:raw:2026-09-06T23:30:Notre Dame@Wisconsin"
    ml_home = _by(cfb_rows, gid, "ml", "home")
    assert (ml_home.odds, ml_home.prob_raw) == (111, 0.475)  # plus-price
    ml_away = _by(cfb_rows, gid, "ml", "away")
    assert (ml_away.odds, ml_away.prob_raw) == (-4900, 0.98)
    sp_home = _by(cfb_rows, gid, "spread", "home")
    sp_away = _by(cfb_rows, gid, "spread", "away")
    assert (sp_home.line, sp_home.odds, sp_home.prob_raw) == (20.5, -113, 0.53)
    assert (sp_away.line, sp_away.odds, sp_away.prob_raw) == (-20.5, -117, 0.54)
    over = _by(cfb_rows, gid, "total", "over")
    under = _by(cfb_rows, gid, "total", "under")
    assert (over.line, over.odds, over.prob_raw) == (47.5, -117, 0.54)
    assert (under.line, under.odds, under.prob_raw) == (47.5, -108, 0.52)


def test_cfb_mercyhurst_youngstown(cfb_rows: list[GameLine]) -> None:
    gid = "cfb:raw:2026-08-27T22:00:Mercyhurst@Youngstown State"
    assert _by(cfb_rows, gid, "ml", "home").odds == -4900
    assert _by(cfb_rows, gid, "ml", "away").odds == 1900
    sp_home = _by(cfb_rows, gid, "spread", "home")
    assert (sp_home.line, sp_home.odds, sp_home.prob_raw) == (-27.5, -186, 0.65)
    sp_away = _by(cfb_rows, gid, "spread", "away")
    assert (sp_away.line, sp_away.odds, sp_away.prob_raw) == (27.5, -120, 0.545)


def test_stamps_scraped_at_and_run_id() -> None:
    ts = datetime(2026, 8, 23, 12, 0, tzinfo=timezone.utc)
    rows = parse(_load("nfl"), "nfl", scraped_at=ts, run_id="r1")
    assert all(r.scraped_at == ts and r.run_id == "r1" for r in rows)
    assert all("|" not in r.game_id for r in rows)


@pytest.mark.parametrize("sport", ["nfl", "cfb"])
def test_allowlisted_market_responses_preserve_main_and_alternates(sport: str) -> None:
    """Sept 23 public app response: markets nest events, and omit is_consensus."""
    payload = _load(f"{sport}_markets")
    before = json.dumps(payload, sort_keys=True)
    ts = datetime(2026, 9, 23, 16, 0, tzinfo=timezone.utc)
    rows = parse(payload, sport, scraped_at=ts, run_id="new-api")
    assert len(rows) == 10
    assert sum(r.is_main for r in rows) == 6
    assert all(r.sport == sport and r.scraped_at == ts and r.run_id == "new-api" for r in rows)
    for group, response in payload.items():
        for market in response["data"]["market"]:
            event = market["event"]
            selected = [r for r in rows if r.source_id == f"{event['id']}:{market['id']}"]
            assert len(selected) == 2
            assert all(r.is_main == (group == "main") for r in selected)
            for row in selected:
                outcome = next(o for o in market["outcomes"] if o["type"].lower() == row.side)
                assert row.prob_raw == outcome["available"]
                assert row.odds == prob_to_american(outcome["available"])
                if row.market == "spread":
                    assert row.line == (market["strike"] if row.side == "home" else -market["strike"])
                elif row.market == "total":
                    assert row.line == market["strike"]
                    assert row.outcome_ids == {o["type"].lower(): o["id"] for o in market["outcomes"]}
                else:
                    assert row.line is None
    assert json.dumps(payload, sort_keys=True) == before
    assert parse(payload, "cfb" if sport == "nfl" else "nfl") == []


@pytest.mark.parametrize("sport", ["nfl", "cfb"])
def test_current_public_response_uses_competitor_ids_and_total_descriptions(sport: str) -> None:
    """Trimmed Oct 8 live captures: reverse-ordered outcomes lack outcome.type."""
    payload = _load(f"{sport}_markets_current")
    before = deepcopy(payload)
    rows = parse(payload, sport)
    assert len(rows) == (9 if sport == "nfl" else 10)
    assert sum(r.is_main for r in rows) == 6
    for group, response in payload.items():
        for market in response["data"]["market"]:
            event = market["event"]
            selected = [r for r in rows if r.source_id == f"{event['id']}:{market['id']}"]
            assert len(selected) == sum(o["available"] is not None for o in market["outcomes"])
            assert all(r.is_main == (group == "main") for r in selected)
            if market["type"] == "TOTAL":
                assert {r.side for r in selected} <= {"over", "under"}
                assert all(r.line == market["strike"] for r in selected)
                assert all(r.outcome_ids == {
                    o["description"].split()[0].lower(): o["id"] for o in market["outcomes"]
                } for r in selected)
            else:
                assert {r.side for r in selected} <= {"home", "away"}
            for row in selected:
                if row.market == "total":
                    outcome = next(o for o in market["outcomes"] if o["description"].lower().startswith(row.side))
                else:
                    team_id = event["game"][row.side + "Team"]["id"]
                    outcome = next(o for o in market["outcomes"] if o["competitor"]["id"] == team_id)
                    if row.market == "spread":
                        assert row.line == (market["strike"] if row.side == "home" else -market["strike"])
                assert row.prob_raw == outcome["available"]
                assert row.odds == prob_to_american(outcome["available"])
    assert payload == before


def test_public_catalog_uses_opposing_bids_and_ignores_order() -> None:
    payload = json.loads((FIX / "catalog_nfl.json").read_text(encoding="utf-8"))
    rows = parse(payload, "nfl")
    assert len(rows) == 10
    assert len({r.game_id for r in rows}) == 1
    gid = provisional_game_id(
        "nfl", datetime(2026, 10, 25, 20, 25, tzinfo=timezone.utc), "Green Bay Packers", "Detroit Lions",
    )
    assert {r.game_id for r in rows} == {gid}
    home = _by(rows, rows[0].game_id, "spread", "home")
    away = _by(rows, rows[0].game_id, "spread", "away")
    assert (home.line, home.prob_raw, away.line, away.prob_raw) == (-3.5, 0.5, 3.5, 0.5)
    assert home.source_id == "e-lions:spread-main"
    alt = _by(rows, rows[0].game_id, "spread", "home", main=False)
    assert alt.line == 14.5 and alt.prob_raw == 0.8
    over = _by(rows, rows[0].game_id, "total", "over")
    under = _by(rows, rows[0].game_id, "total", "under")
    assert (over.line, over.prob_raw, under.prob_raw) == (45.5, 0.5, 0.5)
    assert over.outcome_ids == {"over": "o1", "under": "u1"}
    ml_home = _by(rows, rows[0].game_id, "ml", "home")
    ml_away = _by(rows, rows[0].game_id, "ml", "away")
    assert (ml_home.prob_raw, ml_away.prob_raw, ml_home.line) == (0.4, 0.6, None)
    assert "Dallas" not in rows[0].game_id
    assert gid.startswith("nfl:raw:")


def test_nbx_book_overrides_last_trade() -> None:
    payload = {
        "source": "nbx",
        "open_markets": {"SPREAD": [{
            "id": "m1", "type": "SPREAD", "strike": -3.5, "league": "NFL", "status": "OPEN", "eventId": "e1",
            "outcomes": [
                {"id": "h", "type": "Home", "index": 1, "last": 0.1, "description": "home"},
                {"id": "a", "type": "Away", "index": 0, "last": 0.9, "description": "away"},
            ],
            "event": {"id": "e1", "status": "OPEN_PREGAME", "game": {
                "scheduledStart": "2026-11-26T17:30:00Z",
                "homeTeam": {"id": "det", "name": "Detroit Lions"},
                "awayTeam": {"id": "gb", "name": "Green Bay Packers"},
            }},
        }]},
        "event_books": {"e1": [{"id": "m1", "book": {"outcomeLadders": [
            {"outcomeId": "h", "bids": [{"price": 0.5, "qty": 100}]},
            {"outcomeId": "a", "bids": [{"price": 0.25, "qty": 100}]},
        ]}}]},
    }
    rows = parse(payload, "nfl")
    home = next(r for r in rows if r.side == "home")
    away = next(r for r in rows if r.side == "away")
    assert home.prob_raw == 0.75 and away.prob_raw == 0.5
    assert home.line == -3.5 and away.line == 3.5


@pytest.mark.parametrize("book,expected", [
    (None, []),
    ({"outcomeLadders": [{"outcomeId": "a", "bids": [{"price": 0.25, "qty": 100}]}]}, [("home", 0.75, -300)]),
])
def test_nbx_requires_executable_taker_price(book, expected) -> None:
    payload = {
        "source": "nbx",
        "open_markets": {"MONEY": [{
            "id": "m1", "type": "MONEY", "strike": 0, "league": "NFL", "status": "OPEN", "eventId": "e1",
            "outcomes": [
                {"id": "h", "type": "Home", "index": 0, "last": 0.6, "description": "home"},
                {"id": "a", "type": "Away", "index": 1, "last": 0.4, "description": "away"},
            ],
            "event": {"id": "e1", "status": "OPEN_PREGAME", "game": {
                "scheduledStart": "2026-11-26T17:30:00Z",
                "homeTeam": {"id": "det", "name": "Detroit Lions"},
                "awayTeam": {"id": "gb", "name": "Green Bay Packers"},
            }},
        }]},
        "event_books": {} if book is None else {"e1": [{"id": "m1", "book": book}]},
    }
    rows = parse(payload, "nfl")
    # This used to price both last-trade prints. Neither is executable: only
    # an opposing bid may supply a taker price, including in a one-sided book.
    assert [(r.side, r.prob_raw, r.odds) for r in rows] == expected


def test_current_response_does_not_guess_side_or_fill_absent_quotes() -> None:
    payload = _load("nfl_markets_current")
    markets = payload["main"]["data"]["market"]
    spread = next(m for m in markets if m["type"] == "SPREAD")
    spread["outcomes"][0]["competitor"] = {"id": "unknown-team"}
    spread["outcomes"][1]["available"] = None
    spread["outcomes"][1]["last"] = 0.5
    total = next(m for m in markets if m["type"] == "TOTAL")
    for o in total["outcomes"]:
        o["description"] = "Unknown"
    main = [r for r in parse(payload, "nfl") if r.is_main]
    assert {r.market for r in main} == {"ml"}
