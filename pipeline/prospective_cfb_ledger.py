"""Materialize CFB paper opportunities from local captures or the 2026 D1 mirror."""
from __future__ import annotations

import argparse
import csv
import json
import os
import sqlite3
import tempfile
from bisect import bisect_right
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pipeline import paper
from pipeline.resident import OwnerLock
from pipeline.stadiums.roofs import roof_is_covered

FIXED = paper.POLICY["fixed_books"]["cfb"]
BOOKS = paper.POLICY["books"]
THRESHOLDS = paper.POLICY["thresholds_mph"]
FRESH_MINUTES = paper.POLICY["quote_max_age_minutes"]
CAPTURE = "prospective_ifs"
MIRROR = "historical_d1_replay"
DEFAULT_OUTPUT = Path("data/paper/prospective_cfb_ledger.jsonl")


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _minutes(later: datetime, earlier: datetime) -> float:
    return (later - earlier).total_seconds() / 60


def _paired(rows: list[dict], clock: datetime) -> dict | None:
    """A complete unambiguous main-total observation. Never join across clocks."""
    sides = {row["side"]: row for row in rows}
    if len(rows) != 2 or set(sides) != {"under", "over"}:
        return None
    under, over = sides["under"], sides["over"]
    line = paper.number(under.get("line"))
    price, other = paper.number(under.get("odds")), paper.number(over.get("odds"))
    if (line is None or not 0 < line < 150 or line != over.get("line")
            or price is None or other is None or min(abs(price), abs(other)) < 100):
        return None
    return {"book": under["book"], "line": line, "odds": price, "over_odds": other,
            "observed_at": paper.iso(clock)}


def _quote_attempt(quote: dict | None, candidate: dict | None, now: datetime, reason: str | None) -> dict:
    evidence = quote or candidate
    age = _minutes(now, paper.stamp(evidence["observed_at"])) if evidence else None
    return {"quote": quote, "quote_age_minutes": age, "quote_fresh_within_60m": quote is not None,
            "missed_quote": quote is None, "miss_reason": reason if quote is None else None,
            "last_paired_observation": candidate if quote is None else None}


def _capture_attempts(observation: dict, now: datetime) -> dict:
    timestamps = defaultdict(list)
    for row in observation.get("raw_quotes", []):
        clock = paper.stamp(row.get("scraped_at"))
        if (row.get("book") in BOOKS and row.get("market") == "total" and row.get("is_main") is True
                and row.get("game_id") == observation["game_id"] and row.get("sport") == "cfb"
                and clock is not None and clock <= now):
            timestamps[(row["book"], clock)].append(row)
    candidates = {}
    for (book, clock), rows in sorted(timestamps.items()):
        pair = _paired(rows, clock)
        if pair:
            candidates[book] = pair
    attempts = {}
    for book in BOOKS:
        quote = observation["quotes"].get(book)
        candidate = candidates.get(book)
        reason = observation["quote_rejections"].get(book, "no_fresh_paired_total")
        if candidate and _minutes(now, paper.stamp(candidate["observed_at"])) > FRESH_MINUTES:
            reason = "stale_paired_total"
        attempts[book] = _quote_attempt(quote, candidate, now, reason)
    return attempts


def capture_runs(root: Path, audit: Counter) -> tuple[list, dict]:
    """Read archived paper captures or complete local snapshots with request metadata."""
    runs = {}
    for path in sorted(root.rglob("*.json")):
        data = _read_json(path)
        if "observations" in data:
            if data.get("policy_hash") != paper.POLICY_HASH:
                raise ValueError(f"Paper capture policy mismatch in {path}")
            run_id, now, requested = data["run_id"], paper.stamp(data["observed_at"]), data["requested_books"]
            observations = [o for o in data["observations"] if o["sport"] == "cfb"]
        else:
            meta = data.get("meta") or {}
            run_id, now, requested = meta.get("run_id"), paper.stamp(meta.get("last_updated")), meta.get("books_requested")
            if not run_id or not now or not isinstance(requested, list):
                audit["files_without_capture_metadata"] += 1
                continue
            observations = []
            for card in data.get("games", []):
                if card["sport"] == "cfb":
                    obs = paper.observation(card, now)
                    stadium = card.get("stadium") or {}
                    obs["stadium_covered"] = roof_is_covered(stadium.get("roof_type"), stadium.get("roof_state")) or roof_is_covered(None, card.get("roof_state"))
                    observations.append(obs)
        if not observations:
            continue
        if not now or not isinstance(requested, list):
            raise ValueError(f"Missing capture clock or requested books in {path}")
        run = runs.setdefault(run_id, (now, set(requested), {}))
        if (now, set(requested)) != run[:2]:
            raise ValueError(f"Conflicting capture metadata for {run_id}")
        for obs in observations:
            gid = obs["game_id"]
            kick, receipt = paper.stamp(obs["kickoff_utc"]), paper.stamp(obs["forecast"]["fetched_at"])
            covered = obs.get("stadium_covered") or roof_is_covered(None, obs["roof_state"])
            obs["stadium_covered"] = covered
            obs["decision_at"] = paper.iso(now)
            obs["forecast_model"] = "ECMWF IFS"
            # Recheck observation clocks for previously normalized captures as well.
            obs["quotes"] = {book: q for book, q in obs["quotes"].items() if book in BOOKS and kick and now < kick
                             and (clock := paper.stamp(q["observed_at"])) is not None
                             and 0 <= _minutes(now, clock) <= FRESH_MINUTES}
            obs["eligible"] = bool(kick and receipt and receipt <= now < kick and not covered
                                   and not obs["reasons"] and obs["roof_state"] in ("open", "outdoors")
                                   and FIXED in requested)
            if gid in run[2]:
                if run[2][gid] != obs:
                    raise ValueError(f"Conflicting capture for {run_id} / {gid}")
                continue
            if covered:
                audit["covered_forecasts_excluded"] += 1
            if kick is not None and (now >= kick or (receipt is not None and receipt >= kick)):
                audit["post_kickoff_forecasts_excluded"] += 1
            if kick is not None:
                audit["post_kickoff_quote_sides_excluded"] += sum(
                    (clock := paper.stamp(q.get("scraped_at"))) is not None and clock >= kick
                    for q in obs.get("raw_quotes", []))
            run[2][gid] = obs
    if not runs:
        raise ValueError(f"No CFB capture runs in {root}")
    closes = {}
    history = []
    for run_id, (now, _, games) in sorted(runs.items(), key=lambda item: (item[1][0], item[0])):
        for gid, obs in sorted(games.items()):
            game = closes.setdefault(gid, {"kickoff_utc": obs["kickoff_utc"], "quotes": {}})
            if game["kickoff_utc"] != obs["kickoff_utc"]:
                game.update(kickoff_utc=obs["kickoff_utc"], rescheduled=True, quotes={})
            for book, quote in obs["quotes"].items():
                previous = game["quotes"].get(book)
                if not previous or paper.stamp(quote["observed_at"]) > paper.stamp(previous["observed_at"]):
                    game["quotes"][book] = quote
            if obs["eligible"]:
                obs["attempts"] = _capture_attempts(obs, now)
        history.append((run_id, list(games.values())))
    return history, closes


def _mirror_quotes(rows, kicks: dict, audit: Counter) -> dict:
    grouped = defaultdict(list)
    for row in rows:
        gid, book = row["game_id"], row["book"]
        kick, clock = kicks[gid], paper.stamp(row["scraped_at"])
        if not kick or not clock:
            continue
        if clock >= kick:
            audit["post_kickoff_quote_sides_excluded"] += 1
            continue
        if "kickoff_utc" in row and paper.stamp(row["kickoff_utc"]) != kick:
            continue
        grouped[(gid, book, clock)].append(row)
    series = defaultdict(lambda: ([], []))
    for (gid, book, clock), sides in sorted(grouped.items()):
        times, quotes = series[(gid, book)]
        times.append(clock)
        quotes.append(_paired(sides, clock))
    return series


def _mirror_attempt(series, now: datetime) -> dict:
    times, quotes = series
    index = bisect_right(times, now) - 1
    # A later one-sided delta can invalidate the older paired offer.
    pair = quotes[index] if index >= 0 else None
    last_pair = next((quotes[i] for i in range(index, -1, -1) if quotes[i]), None)
    fresh = pair and _minutes(now, paper.stamp(pair["observed_at"])) <= FRESH_MINUTES
    reason = "stale_paired_total" if pair else "latest_observation_unpaired" if index >= 0 else "no_paired_total"
    return _quote_attempt(pair if fresh else None, last_pair, now, reason)


def mirror_runs(path: Path, season: int, audit: Counter) -> tuple[list, dict]:
    """Replay locally archived merged forecasts, with the run finish as the decision clock."""
    uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        games = {r["game_id"]: dict(r) for r in db.execute(
            "SELECT g.*, s.roof_type FROM games g LEFT JOIN stadiums s USING (stadium_id) "
            "WHERE g.sport = 'cfb' AND g.season = ?", (season,))}
        kicks = {gid: paper.stamp(g["kickoff_utc"]) for gid, g in games.items()}
        tables = {}
        for table in ("odds_history", "closings"):
            rows = (dict(r) for r in db.execute(f"SELECT q.* FROM {table} q JOIN games g USING (game_id) "
                                              "WHERE g.sport = 'cfb' AND g.season = ? AND q.market = 'total'", (season,))
                    if r["book"] in BOOKS and (table == "closings" or r["is_main"] == 1))
            tables[table] = _mirror_quotes(rows, kicks, audit)
        weather = [dict(r) for r in db.execute(
            "SELECT w.*, r.finished_at FROM weather_history w JOIN games g USING (game_id) "
            "LEFT JOIN runs r USING (run_id) WHERE g.sport = 'cfb' AND g.season = ? "
            "ORDER BY r.finished_at, w.run_id, w.game_id, w.fetched_at, w.source", (season,))]
    grouped = defaultdict(dict)
    covered_games, post_kick_games = set(), set()
    for raw in weather:
        gid, run_id = raw["game_id"], raw["run_id"]
        game, kick = games[gid], kicks[gid]
        now, fetched = paper.stamp(raw["finished_at"]), paper.stamp(raw["fetched_at"])
        if kick and any(clock and clock >= kick for clock in (now, fetched)):
            audit["post_kickoff_forecasts_excluded"] += 1
            post_kick_games.add(gid)
            continue
        if roof_is_covered(game["roof_type"], game["roof_state"]):
            audit["covered_forecasts_excluded"] += 1
            covered_games.add(gid)
            continue
        # The mirror keeps the latest schedule status, so completed/in-play
        # games can still supply an earlier, time-stamped pregame observation.
        if (not (kick and now and fetched) or not 0 <= _minutes(now, fetched) <= 360
                or not 24 * 60 <= _minutes(kick, now) <= 144 * 60
                or (game["roof_type"] != "open" and game["roof_state"] not in ("open", "outdoors"))
                or game["status"] in ("tbd", "canceled", "cancelled", "postponed")):
            continue
        lead = _minutes(kick, now) / 60
        wind = paper.number(raw["wind_mph"])
        if wind is None or not 0 <= wind < 200:
            continue
        past = grouped[(now, run_id)].get(gid)
        if past and paper.stamp(past["forecast"]["fetched_at"]) >= fetched:
            continue
        attempts = {book: _mirror_attempt(tables["odds_history"].get((gid, book), ([], [])), now) for book in BOOKS}
        grouped[(now, run_id)][gid] = {"game_id": gid, "sport": "cfb", "season": season, "week": game["week"],
                                      "kickoff_utc": paper.iso(kick), "decision_at": paper.iso(now), "lead_day": int(lead // 24),
                                      "stadium_covered": False, "wind_mph": wind, "eligible": True,
                                      "forecast_model": raw["source"], "forecast": {"source": raw["source"],
                                      "fetched_at": paper.iso(fetched), "model_init": None, "publication_at": None, "samples": []},
                                      "attempts": attempts, "quotes": {book: item["quote"] for book, item in attempts.items()
                                                                       if item["quote"] is not None}}
    audit.update(covered_games_excluded=len(covered_games), games_with_post_kickoff_forecasts_excluded=len(post_kick_games))
    closes = {gid: {"kickoff_utc": paper.iso(kick) if kick else None, "quotes": {}} for gid, kick in kicks.items()}
    for (gid, book), (_, pairs) in tables["closings"].items():
        if pairs[-1]:
            closes[gid]["quotes"][book] = pairs[-1]
    return [(run_id, list(games.values())) for (_, run_id), games in sorted(grouped.items())], closes


def _entry(source: str, run_id: str, obs: dict, threshold: int, role: str) -> dict:
    attempts = obs["attempts"]
    best = paper.best_quote(obs["quotes"])
    now = paper.stamp(obs["decision_at"])
    last_best = paper.best_quote({book: attempt["last_paired_observation"] for book, attempt in attempts.items()
                                  if attempt["last_paired_observation"]}) if best is None else None
    forecast = obs["forecast"]
    parts = (source, role, obs["game_id"], str(threshold))
    if role == "control":
        parts += (run_id,)
    return {"entry_id": "|".join(parts), "source": source, "role": role, "run_id": run_id,
            "game_id": obs["game_id"], "season": obs["season"], "week": obs["week"], "lead_day": obs["lead_day"],
            "kickoff_utc": obs["kickoff_utc"], "decision_at_utc": obs["decision_at"], "stadium_covered": False,
            "first_forecast_receipt_utc": paper.iso(paper.stamp(forecast["fetched_at"])),
            "forecast_model": obs["forecast_model"], "forecast_source": forecast["source"],
            "forecast_wind_mph": obs["wind_mph"], "trigger_threshold_mph": threshold, "ifs_samples": forecast["samples"],
            "model_init_utc": forecast["model_init"], "model_publication_utc": forecast["publication_at"],
            "fanduel_quote": attempts[FIXED], "best_book_quote": _quote_attempt(best, last_best, now, "no_eligible_fresh_book"),
            "book_quotes": {book: item["quote"] for book, item in attempts.items() if item["quote"]}}


def select_entries(runs: list, source: str) -> dict:
    entries = {}
    for run_id, observations in runs:
        by_group = defaultdict(list)
        eligible = sorted((o for o in observations if o["eligible"]), key=lambda o: o["game_id"])
        for obs in eligible:
            by_group[paper.control_group(obs)].append(obs)
        for obs in eligible:
            for threshold in THRESHOLDS:
                key = f'{source}|alert|{obs["game_id"]}|{threshold}'
                if obs["wind_mph"] < threshold or key in entries:
                    continue
                alert = _entry(source, run_id, obs, threshold, "alert")
                variants = {"fanduel": FIXED, "best_book": (alert["best_book_quote"]["quote"] or {}).get("book", FIXED)}
                matched = {name: [] for name in variants}
                for control in by_group[paper.control_group(obs)]:
                    if control["game_id"] == obs["game_id"] or control["wind_mph"] >= threshold:
                        continue
                    selected = [name for name, book in variants.items() if book in control["quotes"]]
                    if not selected:
                        continue
                    control_id = f'{source}|control|{control["game_id"]}|{threshold}|{run_id}'
                    if control_id not in entries:
                        entries[control_id] = _entry(source, run_id, control, threshold, "control")
                    for name in selected:
                        matched[name].append(control_id)
                alert["control_ids"] = matched
                entries[key] = alert
    return entries


def results_from_board(path: Path) -> tuple[dict, datetime]:
    data = _read_json(path)
    generated = paper.stamp(data["meta"]["generated_at"])
    if generated is None:
        raise ValueError("Board result export has no generation clock")
    scores = {}
    for row in data["games"]:
        home, away = paper.number(row.get("home_score")), paper.number(row.get("away_score"))
        if row.get("src_result") and home is not None and away is not None and min(home, away) >= 0 and not (home % 1 or away % 1):
            scores[row["game_id"]] = {"actual_total": home + away, "source": row["src_result"],
                                      "kickoff": paper.stamp(row.get("kickoff_utc"))}
    return scores, generated


def results_from_mirror_csv(path: Path, games: dict) -> dict:
    """Load the offline research score export keyed to the same mirror game IDs."""
    scores = {}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            gid = row["game_id"]
            if gid not in games or not row["src"]:
                continue
            home, away = int(row["home_score"]), int(row["away_score"])
            if min(home, away) < 0 or gid in scores:
                raise ValueError(f"Invalid or duplicate final score for {gid}")
            scores[gid] = {"actual_total": home + away, "source": row["src"],
                           "kickoff": paper.stamp(games[gid]["kickoff_utc"])}
    return scores


def _grade_quote(entry: dict | None, close: dict | None, kick: datetime, decision: datetime, total: float | None) -> dict:
    clock = paper.stamp(close["observed_at"]) if close else None
    age = _minutes(kick, clock) if clock and decision < clock < kick else None
    fresh = age is not None and age <= paper.POLICY["close_max_age_minutes"]
    clv = entry["line"] - close["line"] if entry and fresh else None
    profit = None
    if entry and total is not None:
        profit = paper.decimal(entry["odds"]) - 1 if total < entry["line"] else -1.0 if total > entry["line"] else 0.0
    return {"closing_total": close["line"] if fresh else None, "close_observed_at_utc": close["observed_at"] if age is not None else None,
            "close_age_minutes": age, "fresh_final_hour_close": fresh, "clv_pts": clv, "net_roi_post_vig": profit}


def grade_entries(entries: dict, closes: dict, scores: dict, as_of: datetime) -> dict:
    grades = {}
    for key, entry in entries.items():
        kick, decision = paper.stamp(entry["kickoff_utc"]), paper.stamp(entry["decision_at_utc"])
        gid = entry["game_id"]
        game, score = closes.get(gid, {}), scores.get(gid, {})
        rescheduled = (game.get("rescheduled", False) or game.get("kickoff_utc", entry["kickoff_utc"]) != entry["kickoff_utc"]
                       or score.get("kickoff", kick) != kick)
        if kick > as_of and not rescheduled:
            continue
        total = None if rescheduled else score.get("actual_total")
        close = {} if rescheduled else game.get("quotes", {})
        quotes = entry["book_quotes"]
        book_grades = {book: _grade_quote(quotes.get(book), close.get(book), kick, decision, total)
                       for book in (set(quotes) | {FIXED})}
        best = entry["best_book_quote"]["quote"]
        grades[key] = {"status": "excluded_reschedule" if rescheduled else "pending_result" if total is None else "scored",
                       "actual_total": total, "result_source": score.get("source") if total is not None else None,
                       "fanduel": book_grades[FIXED], "best_book": book_grades[best["book"]] if best else None,
                       "book_grades": book_grades}
    for key, entry in entries.items():
        if key not in grades or entry["role"] != "alert":
            continue
        for variant, controls in entry["control_ids"].items():
            result = grades[key][variant]
            if result is None:
                continue
            book = FIXED if variant == "fanduel" else entry["best_book_quote"]["quote"]["book"]
            clvs = [grades.get(control, {}).get("book_grades", {}).get(book, {}).get("clv_pts") for control in controls]
            counted = [clv for clv in clvs if clv is not None]
            result["control_clv_n"] = len(counted)
            result["excess_clv_pts"] = (result["clv_pts"] - sum(counted) / len(counted)
                                         if result["clv_pts"] is not None and counted and len(counted) == len(clvs) else None)
    return grades


def append_ledger(path: Path, entries: dict, grades: dict) -> int:
    """Atomically extend the JSONL byte prefix, with an immutable entry per key."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with OwnerLock(path.with_suffix(".lock")):
        prior = path.read_bytes() if path.exists() else b""
        if prior and not prior.endswith(b"\n"):
            raise ValueError("Ledger has an incomplete final line")
        indexed: dict[str, dict[str, Any]] = {"opportunity": {}, "grade": {}}
        for line in prior.splitlines():
            event = json.loads(line)
            indexed[event["event"]][event["entry_id"]] = event
        pending = []
        for kind, records in (("opportunity", entries), ("grade", grades)):
            for key, record in sorted(records.items()):
                event = {**record, "entry_id": key, "event": kind, "schema_version": 1}
                previous = indexed[kind].get(key)
                if event == previous:
                    continue
                if kind == "opportunity" and previous is not None:
                    raise ValueError(f"Frozen opportunity changed for {key}")
                if kind == "grade" and key not in indexed["opportunity"] and key not in entries:
                    raise ValueError(f"Grade has no frozen opportunity for {key}")
                if kind == "grade" and previous is not None:
                    # Capture can run between weekly score exports. Missing
                    # score input cannot undo a settled or excluded result.
                    if previous["status"] == "excluded_reschedule":
                        continue
                    if previous["actual_total"] is not None and event["status"] == "pending_result":
                        continue
                pending.append(json.dumps(event, sort_keys=True, allow_nan=False).encode("utf-8") + b"\n")
        if not pending and path.exists():
            return 0
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as out:
                temporary = Path(out.name)
                out.write(prior)
                out.writelines(pending)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return len(pending)


def _counts(entries: dict, grades: dict) -> dict:
    counts = {}
    for role in ("alert", "control"):
        rows = [row for row in entries.values() if row["role"] == role]
        cohorts = {"rows": len(rows), "unique_games": len({r["game_id"] for r in rows}),
                   "scored": sum(grades.get(r["entry_id"], {}).get("actual_total") is not None for r in rows)}
        for variant, quote_name in (("fanduel", "fanduel_quote"), ("best_book", "best_book_quote")):
            fresh = sum(row[quote_name]["quote_fresh_within_60m"] for row in rows)
            close = [(grades.get(r["entry_id"], {}).get(variant) or {}) for r in rows]
            cohorts[variant] = {"fresh_quotes": fresh, "missed_quotes": len(rows) - fresh,
                                "fresh_closes": sum(bool(c.get("fresh_final_hour_close")) for c in close),
                                "clv_n": sum(c.get("clv_pts") is not None for c in close),
                                "roi_n": sum(c.get("net_roi_post_vig") is not None for c in close)}
        counts[role] = cohorts
    return counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--captures", type=Path, help="Directory of local paper captures or complete snapshot history")
    inputs.add_argument("--mirror", type=Path, help="Local read-only D1 SQLite mirror")
    parser.add_argument("--season", type=int, default=2026, help="Season to replay from the mirror")
    parser.add_argument("--results", type=Path, help="Local weekly backtest board JSON with sourced scores")
    parser.add_argument("--mirror-scores", type=Path, help="Optional offline score CSV keyed to the D1 mirror (game_id, home_score, away_score, src)")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args(argv)
    if args.mirror_scores and not args.mirror:
        parser.error("--mirror-scores requires --mirror")
    audit: Counter = Counter()
    audit.update({"covered_forecasts_excluded": 0, "post_kickoff_forecasts_excluded": 0,
                  "post_kickoff_quote_sides_excluded": 0})
    if args.mirror:
        runs, closes = mirror_runs(args.mirror, args.season, audit)
    else:
        runs, closes = capture_runs(args.captures, audit)
    scores, now = results_from_board(args.results) if args.results else ({}, datetime.now(timezone.utc))
    if args.mirror_scores:
        scores = {**results_from_mirror_csv(args.mirror_scores, closes), **scores}
        now = datetime.now(timezone.utc)
    entries = select_entries(runs, MIRROR if args.mirror else CAPTURE)
    grades = grade_entries(entries, closes, scores, now)
    added = append_ledger(args.output, entries, grades)
    print(json.dumps({"runs": len(runs), "events_appended": added, "exclusions": dict(audit), **_counts(entries, grades)}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
