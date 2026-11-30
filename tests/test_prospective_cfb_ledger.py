from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timedelta, timezone

import pytest

from pipeline import paper
from pipeline import prospective_cfb_ledger as ledger

DECISION = datetime(2026, 9, 3, 18, tzinfo=timezone.utc)
KICK = DECISION + timedelta(hours=48)


def _quote(gid, when, book="fanduel", total=50, under=-110):
    return [{"game_id": gid, "sport": "cfb", "book": book, "market": "total", "is_main": True,
             "side": side, "line": total, "odds": odds, "scraped_at": paper.iso(when)}
            for side, odds in (("under", under), ("over", -110))]


def _card(gid, wind=12, *, now=DECISION, kick=KICK, roof="open", roof_type="open", week=2, quotes=None):
    return {"game_id": gid, "sport": "cfb", "season": 2026, "week": week, "status": "scheduled",
            "kickoff_utc": paper.iso(kick), "stadium": {"roof_type": roof_type, "roof_state": roof},
            "weather": {"fetched_at": paper.iso(now - timedelta(minutes=1)), "point_aged": False,
                        "paper_ifs": [{"t": paper.iso(kick.replace(minute=0) + timedelta(hours=i)), "wind_mph": wind}
                                      for i in range(4)]},
            "paper_quotes": [] if quotes is None else quotes}


def _capture(tmp_path, run_id, now, cards, requested=("fanduel",)):
    (tmp_path / f"{run_id}.json").write_text(json.dumps({"meta": {"run_id": run_id, "last_updated": paper.iso(now),
                                                                  "books_requested": list(requested)}, "games": cards}),
                                            encoding="utf-8")


def _replay(tmp_path, audit=None):
    runs, closes = ledger.capture_runs(tmp_path, Counter() if audit is None else audit)
    return ledger.select_entries(runs, ledger.CAPTURE), closes


def test_paired_quote_requires_complete_clock_and_freezes_stale_or_missing(tmp_path):
    cutoff = DECISION - timedelta(minutes=60)
    _capture(tmp_path, "initial", DECISION, [
        _card("boundary", quotes=[*_quote("boundary", cutoff), *_quote("boundary", cutoff, "pinnacle", 51, -120)]),
        _card("stale", quotes=_quote("stale", cutoff - timedelta(seconds=1))),
        _card("one-sided", quotes=_quote("one-sided", cutoff)[1:]),
        _card("split-clock", quotes=[_quote("split-clock", cutoff)[0], _quote("split-clock", DECISION)[1]]),
    ])
    later = DECISION + timedelta(minutes=1)
    _capture(tmp_path, "later", later, [_card("stale", now=later, quotes=_quote("stale", later))])
    entries, _ = _replay(tmp_path)
    rows = {row["game_id"]: row for row in entries.values()}
    assert rows["boundary"]["fanduel_quote"]["quote_fresh_within_60m"] is True
    assert rows["boundary"]["fanduel_quote"]["quote_age_minutes"] == 60
    assert rows["boundary"]["best_book_quote"]["quote"]["book"] == "pinnacle"
    stale = rows["stale"]["fanduel_quote"]
    assert stale["missed_quote"] and stale["quote"] is None and stale["quote_age_minutes"] > 60
    assert stale["miss_reason"] == "stale_paired_total" and rows["stale"]["run_id"] == "initial"
    for gid in ("one-sided", "split-clock"):
        assert rows[gid]["fanduel_quote"]["missed_quote"] and rows[gid]["fanduel_quote"]["quote_age_minutes"] is None


def test_mirror_pairs_are_never_carried_through_a_one_sided_update():
    older = DECISION - timedelta(minutes=60)
    quote = ledger._paired(_quote("game", older), older)
    assert ledger._mirror_attempt(([older], [quote]), DECISION)["quote_fresh_within_60m"] is True
    missed = ledger._mirror_attempt(([older, DECISION], [quote, None]), DECISION)
    assert missed["missed_quote"] and missed["miss_reason"] == "latest_observation_unpaired"
    assert missed["last_paired_observation"] == quote and missed["quote_age_minutes"] == 60


def test_matches_only_quiet_exposed_same_run_week_and_lead_bin(tmp_path):
    _capture(tmp_path, "first", DECISION, [
        _card("trigger", wind=15, quotes=_quote("trigger", DECISION)),
        _card("eligible", wind=7, quotes=_quote("eligible", DECISION)),
        _card("week", wind=7, week=3, quotes=_quote("week", DECISION)),
        _card("lead", wind=7, kick=KICK - timedelta(hours=2), quotes=_quote("lead", DECISION)),
        _card("covered-low", wind=7, roof="covered", quotes=_quote("covered-low", DECISION)),
        _card("covered-high", wind=24, roof="retractable-closed", roof_type="retractable"),
        _card("dome", wind=24, roof_type="dome"),
        _card("kickoff", wind=24, kick=DECISION),
    ])
    _capture(tmp_path, "weather-only", DECISION - timedelta(minutes=2), [_card("not-attempted", wind=24)], requested=())
    audit = Counter()
    entries, _ = _replay(tmp_path, audit)
    assert {row["game_id"] for row in entries.values()} == {"trigger", "eligible"}
    assert len(entries) == 4
    for entry in entries.values():
        assert entry["stadium_covered"] is False and len(entry["ifs_samples"]) == 4
        if entry["role"] == "alert":
            [control_key] = entry["control_ids"]["fanduel"]
            assert entries[control_key]["trigger_threshold_mph"] == entry["trigger_threshold_mph"]
            assert entries[control_key]["run_id"] == entry["run_id"]
    assert audit["covered_forecasts_excluded"] == 3 and audit["post_kickoff_forecasts_excluded"] == 1


def test_append_and_grade_preserve_first_price_and_append_corrections(tmp_path):
    raw = tmp_path / "captures"
    raw.mkdir()
    _capture(raw, "entry", DECISION, [_card("game", quotes=_quote("game", DECISION, total=50))])
    close_at = KICK - timedelta(minutes=60)
    _capture(raw, "closing", close_at, [_card("game", now=close_at, quotes=_quote("game", close_at, total=48))])
    _capture(raw, "live", KICK, [_card("game", now=KICK, quotes=_quote("game", KICK, total=38))])
    entries, closes = _replay(raw)
    out = tmp_path / "ledger.jsonl"
    assert ledger.append_ledger(out, entries, {}) == 1
    frozen = out.read_bytes()
    assert ledger.append_ledger(out, entries, {}) == 0
    assert ledger.grade_entries(entries, closes, {}, close_at) == {}

    scores = {"game": {"actual_total": 49, "source": "espn", "kickoff": KICK}}
    results = ledger.grade_entries(entries, closes, scores, KICK)
    [key] = entries
    assert results[key]["actual_total"] == 49
    result = results[key]["fanduel"]
    assert result["closing_total"] == 48 and result["fresh_final_hour_close"] and result["close_age_minutes"] == 60
    assert result["clv_pts"] == 2 and result["net_roi_post_vig"] == pytest.approx(100 / 110)
    assert ledger.append_ledger(out, entries, results) == 1
    assert ledger.append_ledger(out, entries, results) == 0
    assert ledger.append_ledger(out, entries, ledger.grade_entries(entries, closes, {}, KICK)) == 0
    assert out.read_bytes().startswith(frozen)

    scores["game"]["actual_total"] = 50
    correction = ledger.grade_entries(entries, closes, scores, KICK)
    assert correction[key]["fanduel"]["net_roi_post_vig"] == 0
    assert ledger.append_ledger(out, entries, correction) == 1
    assert [json.loads(line)["event"] for line in out.read_text().splitlines()] == ["opportunity", "grade", "grade"]
    with pytest.raises(ValueError, match="Frozen opportunity changed"):
        ledger.append_ledger(out, {key: {**entries[key], "forecast_wind_mph": 16}}, correction)
