"""Append-only, standard-library storage. All public instants must be aware.

Schema v4 is change-only and slim. A quote, forecast or game row is appended
only when its *semantic value* differs from the latest logged one for that key;
scrape clocks and provider metadata never force a row. Every successful
(book, sport) scrape writes small per-market ``coverage`` rows (keys NULL); a
failed or partial scrape writes coverage that lists only the (game, side) pairs
it actually listed. "This quote was still live and unchanged at T" is the last
change row plus a later coverage row that confirms it with no logged row for the
key in between (withdrawals are rows). Only a successful (book, sport) withdraws.

Only main lines are logged: every production store compared here (openers,
latest, history, closings) is main-lines-only, and raw captures keep alternates
and provider payloads verbatim, so rows carry a capture reference instead.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import zlib
from dataclasses import dataclass, fields, is_dataclass
from datetime import datetime, timezone
from pathlib import Path

from pipeline.contracts import Game, GameLine, WeatherForecast

SCHEMA_VERSION = 4
MARKETS = ("ml", "spread", "total")
# Clocks and provider metadata, not values: they move without the forecast moving.
# lead_hours is time-to-kickoff; run_time is the fetch's model-run stamp (it moved
# on 140 of 152 consecutive-run pairs in production while values did not).
FORECAST_CLOCKS = ("lead_hours", "run_time", "point_source_updated_at", "ensemble_fetched_at")
_FORECAST_CLOCKS_SET = frozenset(FORECAST_CLOCKS)
_SCHEMA_SQL = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
_EXPECTED_SCHEMA_OBJECTS = frozenset({
    "schema_version", "runs", "captures", "game_observations",
    "quote_observations", "coverage", "forecast_observations",
    "run_clock", "game_asof", "game_clock", "quote_asof",
    "quote_head", "coverage_scope", "forecast_asof",
})
_PY311 = sys.version_info >= (3, 11)
_DC_FIELDS: dict[type, tuple[str, ...]] = {}
_FC_CONTENT_FIELDS: dict[type, tuple[str, ...]] = {}

_QUOTE_COLS = (
    "game_id,sport,book,market,side,line,odds,prob_raw,observed_at,recorded_at,"
    "quote_at,kind,cap,expires_at,actionable_until,opening_line,opening_odds,"
    "opened_at,opening_source"
)
_INSERT_QUOTE_SQL = (
    f"INSERT INTO quote_observations ({_QUOTE_COLS}) "
    "SELECT ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,? WHERE NOT EXISTS ("
    "SELECT 1 FROM quote_observations WHERE game_id=? AND book=? AND market=? AND side=? "
    "AND observed_at=? AND recorded_at=? AND kind=?)"
)
_INSERT_COVER_SQL = (
    "INSERT INTO coverage (cap, book, sport, market, observed_at, recorded_at, keys) "
    "SELECT ?,?,?,?,?,?,? WHERE NOT EXISTS ("
    "SELECT 1 FROM coverage WHERE book=? AND sport=? AND market=? AND recorded_at=? AND cap=?)"
)
_HEADS_SQL = (
    "SELECT game_id, market, side, kind, line, odds, prob_raw, observed_at, quote_at, "
    "expires_at, actionable_until, opening_line, opening_odds, opened_at, opening_source "
    "FROM quote_observations WHERE rowid IN ("
    "SELECT CAST(substr(MAX(recorded_at || '|' || printf('%016d', rowid)), -16) AS INTEGER) "
    "FROM quote_observations WHERE book=? AND sport=? AND recorded_at<=? "
    "GROUP BY game_id, market, side)"
)

# Column indices in _HEADS_SQL result tuples.
_H_GAME, _H_MARKET, _H_SIDE, _H_KIND = 0, 1, 2, 3
_H_LINE, _H_ODDS, _H_PROB_RAW, _H_OBS_AT, _H_QUOTE_AT = 4, 5, 6, 7, 8
_H_EXP, _H_ACT, _H_OPEN_LINE, _H_OPEN_ODDS, _H_OPEN_AT, _H_OPEN_SRC = 9, 10, 11, 12, 13, 14


def _dc_field_names(cls: type) -> tuple[str, ...]:
    names = _DC_FIELDS.get(cls)
    if names is None:
        names = tuple(f.name for f in fields(cls))
        _DC_FIELDS[cls] = names
    return names


def _fc_content_fields(cls: type) -> tuple[str, ...]:
    names = _FC_CONTENT_FIELDS.get(cls)
    if names is None:
        names = tuple(n for n in _dc_field_names(cls) if n not in _FORECAST_CLOCKS_SET)
        _FC_CONTENT_FIELDS[cls] = names
    return names


class UnsupportedSchema(ValueError):
    """The cached log was written by an unknown (e.g. older or newer) schema version."""


@dataclass(frozen=True, order=True)
class MarketKey:
    game_id: str
    book: str
    market: str


@dataclass(frozen=True, order=True)
class QuoteKey:
    game_id: str
    book: str
    market: str
    side: str

    @property
    def pair(self) -> MarketKey:
        return MarketKey(self.game_id, self.book, self.market)


def _require_aware(value: datetime) -> None:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("an aware datetime is required")


def utc(value: datetime) -> str:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("an aware datetime is required")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def instant(value: str) -> datetime:
    if _PY311:
        return datetime.fromisoformat(value)
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _json_default(value):
    if isinstance(value, datetime):
        return utc(value)
    if is_dataclass(value) and not isinstance(value, type):
        return {n: getattr(value, n) for n in _dc_field_names(type(value))}
    if isinstance(value, bytes):
        return value.hex()
    raise TypeError(type(value).__name__)


def encode(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False, default=_json_default)


def identity(value) -> str:
    return hashlib.sha256(encode(value).encode("utf-8")).hexdigest()


def connect(path: str | Path = ":memory:") -> sqlite3.Connection:
    """Create schema, reject unknown versions, and return a caller-owned connection.

    Use contextlib.closing(connect(path)) to close it; sqlite's context manager
    commits/rolls back but does not close a connection. Parent must already exist.
    """
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        existing = conn.execute("SELECT name FROM sqlite_master WHERE name='schema_version'").fetchone()
        if existing:
            if [r[0] for r in conn.execute("SELECT version FROM schema_version")] != [SCHEMA_VERSION]:
                raise UnsupportedSchema("unsupported observation-log schema version")
            objects = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'index')")}
            if _EXPECTED_SCHEMA_OBJECTS.issubset(objects):
                return conn
        conn.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA_SQL + "\nDELETE FROM schema_version;\n"
                           f"INSERT INTO schema_version VALUES ({SCHEMA_VERSION});\nCOMMIT;")
    except Exception:
        conn.close()
        raise
    return conn


open = connect


def insert(conn, table, row):
    """Idempotent by content hash (small tables: runs, games, forecasts)."""
    row = {"id": identity(row), **row}
    conn.execute(f"INSERT OR IGNORE INTO {table} ({','.join(row)}) VALUES ({','.join('?' for _ in row)})", tuple(row.values()))


def _game_heads(conn, game_ids: list[str], stamp: str) -> dict[str, tuple]:
    if not game_ids:
        return {}
    cur = conn.cursor()
    cur.row_factory = None
    out: dict[str, tuple] = {}
    for i in range(0, len(game_ids), 900):
        chunk = game_ids[i:i + 900]
        placeholders = ",".join("?" for _ in chunk)
        rows = cur.execute(
            "SELECT game_id, kickoff, sport, season, week, payload FROM game_observations "
            "WHERE id IN (SELECT substr(m, instr(m, '|') + 1) FROM ("
            "SELECT MAX(observed_at || '|' || id) AS m FROM game_observations "
            f"WHERE game_id IN ({placeholders}) AND observed_at<=? GROUP BY game_id))",
            (*chunk, stamp),
        ).fetchall()
        for r in rows:
            out[r[0]] = r[1:]
    return out


def _games(conn, games, run_id, now):
    if not games:
        return
    stamp = utc(now)
    heads = _game_heads(conn, list({g.game_id for g in games}), stamp)
    for game in games:
        kickoff = utc(game.kickoff_utc)
        payload = encode(game)
        vals = (kickoff, game.sport, game.season, game.week, payload)
        if heads.get(game.game_id) != vals:
            row = dict(game_id=game.game_id, observed_at=stamp, run_id=run_id,
                       kickoff=kickoff, sport=game.sport, season=game.season,
                       week=game.week, payload=payload)
            insert(conn, "game_observations", row)
            heads[game.game_id] = vals


def append_games(conn: sqlite3.Connection, games: list[Game], *, run_id: str, observed_at: datetime):
    with conn:
        _games(conn, games, run_id, observed_at)


def _run(conn, run_id, stage, now, started_at, attempted, successful, sports=()):
    insert(conn, "runs", dict(run_id=run_id, stage=stage, started_at=utc(started_at or now),
                             finished_at=utc(now), attempted=encode(sorted(attempted)), successful=encode(sorted(successful)),
                             books=encode(sorted({b for b, _ in attempted | successful})),
                             sports=encode(sorted(set(sports) | {s for _, s in attempted | successful}))))


def key_of(row) -> QuoteKey:
    return QuoteKey(row["game_id"], row["book"], row["market"], row["side"])


def _capture(conn, capture_id, run_id) -> int:
    conn.execute("INSERT OR IGNORE INTO captures (capture_id, run_id) VALUES (?, ?)", (capture_id, run_id))
    return conn.execute("SELECT cap FROM captures WHERE capture_id=?", (capture_id,)).fetchone()[0]


def _ttl(row):
    """Expiry as an offset from the observation clock: rolling-expiry quotes (BetCris) keep it fixed."""
    exp, act = row["expires_at"], row["actionable_until"]
    if not exp and not act:
        return (None, None)
    at = instant(row["observed_at"])
    return ((instant(exp) - at) if exp else None, (instant(act) - at) if act else None)


def semantic(row):
    """What a consumer can act on. Scrape clocks, run ids and provider metadata are excluded.

    prob_raw is a provider value (exchange fair price), so it counts. Expiry counts
    as an offset; queries shift it with the confirmation clock.
    """
    return (row["line"], row["odds"], row["prob_raw"], row["opening_line"], row["opening_odds"],
            row["opened_at"], row["opening_source"], _ttl(row))


def _heads(conn, book, sport, stamp):
    """Newest logged row per (game, market, side) of one book/sport, via the quote_head index."""
    cur = conn.cursor()
    cur.row_factory = None
    rows = cur.execute(_HEADS_SQL, (book, sport, stamp)).fetchall()
    return {(r[0], r[1], r[2]): r for r in rows}


def _line_matches_head(head: tuple | None, line: GameLine, obs_dt: datetime) -> bool:
    if head is None or head[_H_KIND] != "quote":
        return False
    if (head[_H_LINE] != line.line or head[_H_ODDS] != line.odds
            or head[_H_PROB_RAW] != line.prob_raw
            or head[_H_OPEN_LINE] != line.opening_line
            or head[_H_OPEN_ODDS] != line.opening_odds
            or head[_H_OPEN_SRC] != line.opening_source):
        return False
    h_open_at = head[_H_OPEN_AT]
    if line.opened_at is None:
        if h_open_at is not None:
            return False
    else:
        if h_open_at is None or h_open_at != utc(line.opened_at):
            return False
    h_exp, h_act = head[_H_EXP], head[_H_ACT]
    l_exp, l_act = line.expires_at, line.actionable_until
    if h_exp is None and h_act is None and l_exp is None and l_act is None:
        return True
    if (h_exp is None) != (l_exp is None) or (h_act is None) != (l_act is None):
        return False
    h_at = instant(head[_H_OBS_AT])
    if l_exp is not None:
        _require_aware(l_exp)
        if (instant(h_exp) - h_at) != (l_exp - obs_dt):
            return False
    if l_act is not None:
        _require_aware(l_act)
        if (instant(h_act) - h_at) != (l_act - obs_dt):
            return False
    return True


def _append_lines(conn, main, successful, now, stamp, cap):
    """Change-only rows for main lines; returns heads, partial confirmations, and clock mins."""
    groups = {(ln.book, ln.sport) for ln in main} | set(successful)
    heads = {group: _heads(conn, *group, stamp) for group in groups}
    unchanged: dict[tuple[str, str, str], list[tuple[str, str, datetime]]] = {}
    group_min: dict[tuple[str, str], datetime] = {}
    market_min: dict[tuple[str, str, str], datetime] = {}
    to_insert: list[tuple] = []

    for line in main:
        scraped = line.scraped_at
        if scraped is None or scraped is now:
            obs_dt = now
        else:
            _require_aware(scraped)
            obs_dt = scraped
        group = (line.book, line.sport)
        if group in successful:
            prev_g = group_min.get(group)
            if prev_g is None or obs_dt < prev_g:
                group_min[group] = obs_dt
            mk = (line.book, line.sport, line.market)
            prev_m = market_min.get(mk)
            if prev_m is None or obs_dt < prev_m:
                market_min[mk] = obs_dt

        slot = heads[group]
        k = (line.game_id, line.market, line.side)
        if not _line_matches_head(slot.get(k), line, obs_dt):
            obs_str = stamp if obs_dt is now else utc(obs_dt)
            exp_str = utc(line.expires_at) if line.expires_at is not None else None
            act_str = utc(line.actionable_until) if line.actionable_until is not None else None
            open_str = utc(line.opened_at) if line.opened_at is not None else None
            to_insert.append((
                line.game_id, line.sport, line.book, line.market, line.side,
                line.line, line.odds, line.prob_raw, obs_str, stamp,
                None, "quote", cap, exp_str, act_str,
                line.opening_line, line.opening_odds, open_str, line.opening_source,
                line.game_id, line.book, line.market, line.side, obs_str, stamp, "quote",
            ))
            slot[k] = (
                line.game_id, line.market, line.side, "quote",
                line.line, line.odds, line.prob_raw, obs_str, None,
                exp_str, act_str, line.opening_line, line.opening_odds, open_str, line.opening_source,
            )
        elif group not in successful:
            unchanged.setdefault((line.book, line.sport, line.market), []).append((line.game_id, line.side, obs_dt))

    if to_insert:
        conn.executemany(_INSERT_QUOTE_SQL, to_insert)
    return heads, unchanged, group_min, market_min


def _coverage(conn, main, successful, unchanged, cap, now, stamp, group_min=None, market_min=None):
    if group_min is None or market_min is None:
        group_min = {}
        market_min = {}
        for ln in main:
            group = (ln.book, ln.sport)
            if group not in successful:
                continue
            obs_dt = ln.scraped_at or now
            prev_g = group_min.get(group)
            if prev_g is None or obs_dt < prev_g:
                group_min[group] = obs_dt
            mk = (ln.book, ln.sport, ln.market)
            prev_m = market_min.get(mk)
            if prev_m is None or obs_dt < prev_m:
                market_min[mk] = obs_dt

    rows = []
    for book, sport in sorted(successful):
        every = group_min.get((book, sport), now)
        for market in MARKETS:
            clock = market_min.get((book, sport, market), every)
            obs_str = stamp if clock is now else utc(clock)
            rows.append((cap, book, sport, market, obs_str, stamp, None, book, sport, market, stamp, cap))
    for (book, sport, market), seen in sorted(unchanged.items()):
        keys = zlib.compress(encode(sorted((g, s) for g, s, _ in seen)).encode("utf-8"), 6)
        clock = min(c for _, _, c in seen)
        obs_str = stamp if clock is now else utc(clock)
        rows.append((cap, book, sport, market, obs_str, stamp, keys, book, sport, market, stamp, cap))
    if rows:
        conn.executemany(_INSERT_COVER_SQL, rows)


def _withdrawals(conn, seen, heads, successful, stamp, cap):
    """Withdraw main quotes missing from a successful (book, sport) scrape.

    ``heads`` are the newest rows per key, read in SQL through an index, not
    the whole log. Partial scrapes never reach here.
    """
    to_insert = []
    for group in sorted(successful):
        book, sport = group
        for previous in heads.get(group, {}).values():
            if previous[_H_KIND] != "quote":
                continue
            gid, market, side = previous[_H_GAME], previous[_H_MARKET], previous[_H_SIDE]
            if (gid, book, market, side) in seen:
                continue
            quote_at = previous[_H_QUOTE_AT] or previous[_H_OBS_AT]
            to_insert.append((
                gid, sport, book, market, side,
                previous[_H_LINE], previous[_H_ODDS], previous[_H_PROB_RAW], stamp, stamp,
                quote_at, "withdrawn", cap, previous[_H_EXP], previous[_H_ACT],
                previous[_H_OPEN_LINE], previous[_H_OPEN_ODDS], previous[_H_OPEN_AT], previous[_H_OPEN_SRC],
                gid, book, market, side, stamp, stamp, "withdrawn",
            ))
    if to_insert:
        conn.executemany(_INSERT_QUOTE_SQL, to_insert)


def append_odds(conn: sqlite3.Connection, lines: list[GameLine], *, run_id: str, observed_at: datetime,
                games: list[Game] = (), successful: set[tuple[str, str]] = frozenset(),
                attempted: set[tuple[str, str]] = frozenset(), started_at: datetime | None = None):
    """One atomic receipt: facts, changed main quotes, coverage, withdrawals.

    capture_id groups the batch; pairs require a common capture AND canonical
    number. successful is explicit, never inferred from absence of lines.
    Unsuccessful/unscraped pairs cannot withdraw anything and, though the lines
    they did list are logged when changed and confirmed individually, they write
    no full coverage. Alternate lines are not logged (see module docstring).
    """
    stamp = utc(observed_at)
    capture = identity((run_id, stamp, "odds"))
    successful = set(successful)
    main = [ln for ln in lines if ln.is_main]
    with conn:
        _run(conn, run_id, "odds", observed_at, started_at, attempted | successful, successful, {g.sport for g in games} | {ln.sport for ln in lines})
        _games(conn, games, run_id, observed_at)
        cap = _capture(conn, capture, run_id)
        heads, unchanged, group_min, market_min = _append_lines(conn, main, successful, observed_at, stamp, cap)
        _coverage(conn, main, successful, unchanged, cap, observed_at, stamp, group_min, market_min)
        if successful:
            seen = {(x.game_id, x.book, x.market, x.side) for x in main if (x.book, x.sport) in successful}
            _withdrawals(conn, seen, heads, successful, stamp, cap)


def record_withdrawals(conn, lines, successful, *, run_id: str, observed_at: datetime):
    """Standalone successful-coverage receipt; prefer append_odds for atomicity."""
    stamp = utc(observed_at)
    capture = identity((run_id, stamp, "coverage"))
    successful = set(successful)
    main = [ln for ln in lines if ln.is_main]
    with conn:
        _run(conn, run_id, "coverage", observed_at, None, successful, successful)
        cap = _capture(conn, capture, run_id)
        heads = {group: _heads(conn, *group, stamp) for group in successful}
        _coverage(conn, main, successful, {}, cap, observed_at, stamp)
        if successful:
            seen = {(x.game_id, x.book, x.market, x.side) for x in main if (x.book, x.sport) in successful}
            _withdrawals(conn, seen, heads, successful, stamp, cap)


def forecast_content(payload, clocks=FORECAST_CLOCKS) -> dict:
    text = zlib.decompress(payload).decode("utf-8") if isinstance(payload, bytes) else payload
    return {k: v for k, v in json.loads(text).items() if k not in clocks}


def _forecast_heads(conn, game_ids: list[str], stamp: str) -> dict[tuple[str, str], bytes]:
    if not game_ids:
        return {}
    cur = conn.cursor()
    cur.row_factory = None
    out: dict[tuple[str, str], bytes] = {}
    for i in range(0, len(game_ids), 900):
        chunk = game_ids[i:i + 900]
        placeholders = ",".join("?" for _ in chunk)
        rows = cur.execute(
            "SELECT game_id, source, payload FROM forecast_observations "
            "WHERE id IN (SELECT substr(m, instr(m, '|') + 1) FROM ("
            "SELECT MAX(fetched_at || '|' || id) AS m FROM forecast_observations "
            f"WHERE game_id IN ({placeholders}) AND model='merged' AND fetched_at<=? "
            "GROUP BY game_id, source))",
            (*chunk, stamp),
        ).fetchall()
        for gid, src, payload in rows:
            out[(gid, src)] = payload
    return out


def append_forecasts(conn: sqlite3.Connection, forecasts: list[WeatherForecast], *, run_id: str,
                     fetched_at: datetime, games: list[Game] = (), started_at: datetime | None = None):
    """Preserve the entire forecast contract (zlib JSON), change-only on its values.

    model='merged' identifies this contract. Lead hours and fetch clocks do not
    make a new row; lead and hourly valid window are indexed on the rows written.
    """
    stamp = utc(fetched_at)
    active = [fc for fc in forecasts if not fc.retained]
    with conn:
        _run(conn, run_id, "weather", fetched_at, started_at, set(), set(), {g.sport for g in games})
        _games(conn, games, run_id, fetched_at)
        raw_heads = _forecast_heads(conn, list({fc.game_id for fc in active}), stamp)
        parsed_heads: dict[tuple[str, str], dict] = {}
        for fc in active:
            k = (fc.game_id, fc.source)
            new_content = json.loads(encode({n: getattr(fc, n) for n in _fc_content_fields(type(fc))}))
            head_content = parsed_heads.get(k)
            if head_content is None and k in raw_heads:
                head_content = forecast_content(raw_heads[k])
                parsed_heads[k] = head_content
            if head_content is None or head_content != new_content:
                hours = [p.t for p in fc.hourly]
                text = encode(fc)
                row = dict(
                    game_id=fc.game_id, source=fc.source, model="merged", run_id=run_id,
                    fetched_at=stamp, run_time=utc(fc.run_time) if fc.run_time else None,
                    lead_hours=fc.lead_hours, valid_start=utc(min(hours)) if hours else None,
                    valid_end=utc(max(hours)) if hours else None, payload=zlib.compress(text.encode("utf-8"), 6),
                )
                insert(conn, "forecast_observations", row)
                parsed_heads[k] = new_content
