# football_weather — ARCHITECTURE (final design)

Winner design ("reuse-first, lift golf_scraping, ship in phases") merged with judge graft notes. This document is the source of truth for implementation agents. Sections: 1 principles · 2 tiers · 3 repo layout · 4 data model + D1 schema · 5 R2 payloads/state · 6 weather stack · 7 edge model spec (v1 exact + v2) · 8 odds scrapers · 9 scheduling/GitHub Actions · 10 alerts · 11 frontend · 12 Worker/API · 13 robustness contracts · 14 secrets · 15 risks.

---

## 1. Principles

1. **golf_scraping is the template.** Copy files by path (see AUDIT §7), rename golf→game concepts. Same three tiers: CF Worker scheduler → GitHub Actions Python pipeline → CF Worker site over R2 + D1.
2. **Nothing computed in the Worker.** Python on GitHub Actions does schedule → stadiums → weather → impact model → odds → fair/edges → alerts → outputs. Worker only serves assets, proxies R2 JSON, runs small D1 reads, and dispatches workflows.
3. **Raw-first capture.** Every scraper and weather fetch persists the verbatim response to R2 `raw/{sport}/{run_id}/{source}.json` (+ manifest of sha256s) BEFORE parsing. Parsers are pure functions in `pipeline/odds/parsers/` and `pipeline/weather/parsers/` tested from scrubbed fixtures in `tests/fixtures/raw/{source}/`. Book breakage = fixture refresh; recent runs are replayable. (The old pipeline died because nothing raw survived.) Raw captures are a 10-day replay window, not a permanent archive: an R2 lifecycle rule on `raw/` expires them after 10 days (owner decision 2026-12-08). Keep any capture needed longer as a fixture or local copy before it expires.
4. **Degradation records, not silent fallbacks.** Every fallback emits `Degradation{component, reason, severity in info|warn|error, run_id}` into `meta.json.degradations[]`; the site renders banners. In-run SYSTEM texts stay off unless `TELEGRAM_SYSTEM_ALERTS=1`. A rejected publish, or a failed gate or main (light) build, pages without that switch. A Playwright/BetOnline failure pages only when the switch is on.
5. **Idempotent, identity-stamped.** `run_id = f"{sport}-{utc_ts:%Y%m%dT%H%M%SZ}-{sha7}"` threaded through every row and state file. D1 writes are `INSERT OR IGNORE` on natural keys. Every R2 state JSON carries `schema_version` and passes through `migrate()` on load.
6. **Two-phase publish + self-check.** Data payloads → state files → `meta.json` last; then re-fetch `meta.json`, assert `run_id`, assert each sport this run rebuilt still has games and is ≥ 50% of its previous count unless `--force`. A single-sport hour keeps the other sport's last board and records `retained_sports` (`{sport: {from_run_id, games, refreshed_at}}`). The site says that sport was carried forward and shows when its weather and prices were last refreshed. Carried cards keep their prices; only `run_id` is restamped. The plain `board/games_<sport>.json` and `board/board.json` keys carry the same bytes as the sealed generation. **Generation retention** (owner decision 2026-12-08): after each publish and its self-check, `python scripts/publish_r2.py prune` (`pipeline.publication.prune_generations`) re-reads the live `board/meta.json` and keeps the generation it points to, the generation published just before it, the generation the pre-run meta pointed to, and every generation published within 10 days of the newest one (anchored on the newest generation's R2 LastModified, not today, so a paused pipeline keeps its last boards). Everything else under `board/generations/` is deleted as whole generations; no other prefix is touched. It deletes nothing if meta is unreadable, the pointed generation is missing from the listing or the listing fails, never fails the run, and `--dry-run` only reports.
7. **No generated data in git** after Phase 2. Retired Streamlit file exports are no longer generated or published; board JSON is the serving contract.
8. **v1 model is the alert model** until backtest/CLV over ≥4 weeks shows v2 ≥ v1. v2 is computed and shown side by side from Phase 5.
9. **Private site.** Basic Auth from day one; Cloudflare Access upgrade path. Never republish raw Kalshi/FanDuel prices publicly.
10. **Tooling weight for a solo repo:** frozen dataclass contracts + parser fixture tests + ruff + pytest + workflow-contract tests = yes. mypy --strict, pandera, structlog, hypothesis = optional, never gating Phases 2–3.

## 2. Tiers

### 2.1 Scheduler — Cloudflare Worker `football-board` `scheduled()`
Copied from `golf_scraping/board/worker/index.js` (`dispatchBoard`, `boardRunActive`, `notifyTelegram`, `ghHeaders`). On each cron fire: (1) write `board/cf_heartbeat.json {ts, cron}` to R2 first; (2) trim in-handler by ET clock (see §9); (3) POST `https://api.github.com/repos/{owner}/football_weather/actions/workflows/pipeline.yml/dispatches` `{ref:'main', inputs:{sport, scope, force}}` using `GH_DISPATCH_TOKEN`; (4) record dispatch failures in Worker logs, with optional Telegram paging only when `TELEGRAM_SYSTEM_ALERTS=1`. GitHub `schedule:` is kept as a backstop.

### 2.2 Pipeline — GitHub Actions `pipeline.yml`, `python -m pipeline.build`
Two jobs: **A `light`** (httpx books + weather + model + edges + alerts + publish, ~2–3 min, no Chromium) and **B `playwright`** (BetOnline + optional FanDuel-Playwright fallback, ~60–90 s scrape, merges into A's output by game_key, gated by `needs.gate.outputs.need_playwright` and `inputs.scope == 'full'`). See §9.

### 2.3 Site — single Worker with `[assets] directory="../web"`
`run_worker_first=["/*"]`, `html_handling="none"`, Basic Auth copied from golf `index.js`. Routes in §12. Frontend vanilla JS + vendored MapLibre GL + uPlot (§11).

### 2.4 Data stores
- **R2 bucket `football-board`**: `board/` served JSON + state; `board/generations/<sha256>/` sealed publications (retention in §1 item 6); `raw/` captures (expire after 10 days by R2 lifecycle rule); `snapshots/{sport}/{season}/{week}/{run_id}.json`.
- **D1 `football-odds`**: dimensions + change-only history + alerts + runs (§4).
- **Git**: code, `data/stadiums.csv`, `data/stadiums_enriched.csv`, `data/teams.csv`, `data/aliases/*.json`, `data/calibration.json`, `data/raw/` cached API JSON per season, `tests/fixtures/`.

## 3. Repo layout

```
football_weather/
  pipeline/
    __init__.py
    build.py                 # orchestrator; CLI --sport nfl|cfb|all --scope full|light|odds|weather|exchanges --print --no-alerts --dry-run --force
    contracts.py             # pydantic frozen models: Game, Stadium, Team, WeatherForecast, OddsQuote(GameLine), Edge, Degradation, RunMeta
    gate_check.py            # httpx-only: prints skip|scrape + need_playwright; fail-open
    run_context.py           # run_id, git_sha, clocks (utc/ET), stage timers
    schedule/
      __init__.py
      nfl.py                 # nflverse games.csv
      cfb.py                 # CFBD /games (Bearer CFBD_API_KEY); ESPN scoreboard fallback
      espn.py                # scoreboard client (venue id, neutralSite) shared fallback
    stadiums/
      __init__.py
      loader.py              # curated + enriched + climatology + teams.csv -> Stadium/Team maps; resolve game->stadium; neutral handling
      build_stadiums.py      # preseason: CFBD /venues + nflverse + Wikidata + OSM MRR + elevation + timezonefinder -> stadiums_enriched.csv (PR)
      climatology.py         # month-specific avg_wind (sep..jan) + avg_temp from Open-Meteo archive (ERA5) per stadium
    weather/
      __init__.py
      openmeteo.py           # forecast / ensemble / historical-forecast / previous-runs clients; batching <=50 points; unit params
      nws.py                 # /points cache + gridpoints ISO8601 duration expansion
      parsers/openmeteo.py   # pure: raw json -> hourly rows
      parsers/nws.py
      merge.py               # per-game window aggregation + stitching -> WeatherForecast
    model/
      __init__.py
      config.py              # ALL constants (tiers, cutoffs, RAIN_SUPPRESS_MONTHS, key numbers, weights) in one place
      impact.py              # gs_fg / away_fg v1 exact + v2
      signals.py             # NFL/CFB/Combined dot rules ported from pages/*.py
      fair.py                # devig, consensus (Pinnacle-weighted), fair lines, pts->prob, edges, confidence
      clv.py                 # closing-line freeze + clv_pts
    odds/
      __init__.py
      base.py                # copied BaseScraper + GameLine dataclass
      teams.py               # normalize_team(sport, raw) via data/aliases + rapidfuzz + unresolved log
      merge.py               # canonicalize, game_key, pivot by book, main-line selection, openers
      betonline.py  betcris.py  fanduel.py  kalshi.py  novig.py  prophetx.py  pinnacle.py  draftkings.py
      parsers/               # pure parse functions per book (input: raw payload, output: list[GameLine])
        betonline.py betcris.py fanduel.py kalshi.py novig.py prophetx.py pinnacle.py draftkings.py
    alerts.py                # notification formatting, policy orchestration, receipts, postmortem
    state.py                 # copied golf board/state.py + schema_version/migrate + D1 rehydrate
    outputs/
      __init__.py
      json_out.py            # site/web/data/*.json + snapshots (allow_nan=False)
      d1_out.py              # data/d1_inserts.sql (INSERT OR IGNORE, chunked 100 rows)
      raw_out.py             # raw/{sport}/{run_id}/... + manifest.json
      r2.py                  # boto3 push (alternative to wrangler in CI); self-check
    backtest.py              # weekly: closings + HRRR actuals + previous-runs -> data/backtest/*.parquet + board/backtest.json
    calibrate.py             # weekly: refit v2 coefficients -> data/calibration.json (PR)
  utils/
    __init__.py
    telegram.py              # copied verbatim (send_message); format helpers moved to pipeline/alerts.py
    state.py                 # copied; matchup_key -> game_id|market|book
    timeutil.py              # ET/UTC helpers, date_label 'SUN 11/09', time_label '01:00 PM'
  data/
    stadiums.csv  stadiums_enriched.csv  climatology.csv  teams.csv  calibration.json
    aliases/nfl.json  aliases/cfb.json
    raw/cfbd_venues_2026.json  raw/wikidata_2026.csv  raw/osm_pitches_2026.json
    raw/cfb_locations_updated.csv         # git show 3aa1fa2
    raw/nfl_stadium_curated.csv           # recovered from csv history
    raw/cfb_stadium_curated.csv           # recovered from xlsx history
    backtest/                             # parquet (gitignored after Phase 6 -> R2)
  site/
    worker/
      wrangler.toml  index.js  package.json
      migrations/0001_init.sql  0002_alerts.sql  0003_runs.sql
      test/worker.test.mjs
    web/
      index.html  app.js  map.js  table.js  drawer.js  charts.js  status.js  styles.css
      vendor/maplibre-gl.js  maplibre-gl.css  uplot.iife.min.js  uplot.min.css
      data/                                # gitignored build output
  scripts/
    recon_book.py            # generic Playwright response logger (copied recon_betcris.py)
  tests/
    fixtures/raw/{betonline,betcris,fanduel,kalshi,novig,prophetx,pinnacle,openmeteo,nws,nflverse,cfbd}/
    fixtures/golden_v1.parquet
    test_impact_v1.py  test_impact_v2.py  test_signals.py  test_fair.py  test_clv.py
    test_betonline_parse.py  test_betcris_parse.py  test_fanduel_parse.py  test_kalshi_ladder.py
    test_novig_parse.py  test_prophetx_parse.py  test_pinnacle_parse.py
    test_merge_aliases.py  test_teams.py  test_weather_merge.py  test_stadium_loader.py
    test_alerts_rules.py  test_state_migrate.py  test_json_out.py  test_d1_out.py
    test_pipeline_workflow.py  test_deploy_workflow.py  test_gate_check.py
  .github/workflows/
    pipeline.yml  deploy.yml  ci.yml  build-stadiums.yml  backtest.yml  calibrate.yml
  main.py                    # copied golf CLI: --book --sport --market --output --headed
  requirements.txt  requirements-dev.txt  pyproject.toml (ruff+pytest config only)
  README.md  CLAUDE.md
  docs/AUDIT.md  ARCHITECTURE.md  PLAN.md
Removed in Phase 4: app.py, pages/, streamlit requirements.
```

## 4. Data model

### 4.1 Canonical keys
- `sport` ∈ {`nfl`,`cfb`}.
- `team_id`: NFL = lowercase nflverse abbr (`sea`,`ne`,`lar`,`lac`,`lv`,`jax`); CFB = slug of CFBD School (`miami-fl`,`texas-am`,`ole-miss`).
- `stadium_id`: own slug (`gillette-stadium`).
- `game_id = f"{sport}:{season}:{week}:{away_id}@{home_id}"`; neutral games keep schedule home/away, `neutral=1`. CFB bowl/playoff week = 16..20 as CFBD reports; `week` for postseason NFL = 19..22.
- Odds key: `f"{game_id}|{market}|{side}|{book}"`; markets `ml|spread|total`; sides `home|away|over|under`.

### 4.2 Stadium ownership and dataclass contracts (`pipeline/contracts.py`, `frozen=True`)

Stadium ownership: `data/stadiums.csv` is human/review-owned (697 identities); `data/stadiums_enriched.csv` is builder-owned (697 rows). The loader joins by stadium_id; each nonblank curated value wins. ERA5 summaries come directly from `data/climatology.csv`, with only differing or summary-missing values retained as curated exceptions. Dome monthly-wind absence is preserved. Full migration evidence and exception lists: [STADIUM_DATA_OWNERSHIP.md](STADIUM_DATA_OWNERSHIP.md). Source markers split mixed columns per cell; existing manual capacity/year values stay curated. No runtime column is dead.

| Column | Owner after split | Original writer(s) | Actual reader(s), beyond generic loader/tests | Regenerate same from builder sources? |
|---|---|---|---|---|
| stadium_id | curated; enrichment join key | seed slug, reviewed additions | schedule, loader indexes, build, outputs, backtests, climate | No: stable identity |
| name | curated | seed, reviewed additions | loader name index, build source matching, outputs/UI | No: reviewed names |
| aliases | curated | seed, hand fixes, overrides | loader name index; schedule venue lookup | No |
| city | curated | seed; CFBD/ESPN blank fill | build/model input, JSON/D1, UI | Only source candidates; no exact guarantee |
| state | curated | seed; CFBD/ESPN blank fill | JSON/D1, UI | Only source candidates |
| country | curated | seed, hand additions | build/weather routing, JSON/D1 | No builder writer |
| lat | curated or enriched by latlon_src; override stays curated | seed, hand fixes; CFBD/OSM | weather/build, backtests, climate, JSON/D1/map | OSM centroid only; reviewed coordinates not reproducible |
| lon | curated or enriched by latlon_src; override stays curated | seed, hand fixes; CFBD/OSM | weather/build, backtests, climate, JSON/D1/map | OSM centroid only |
| elevation_m | curated or enriched by elev_src; override stays curated | seed/manual; CFBD/Wikidata/EPQS/Open-Meteo | loader travel altitude, build/model, backtest, JSON/D1 | Machine candidates yes with identical payload; manual no |
| timezone | curated; future machine candidates enriched | seed/manual; CFBD/timezonefinder | schedule/game local time, climate exporter, D1 | Depends on timezonefinder version; manual no |
| orientation_deg | curated/manual or enriched OSM | seed bucket midpoint, manual override; OSM MRR | build/v2, JSON/D1/compass | OSM geometry yes; manual no |
| orientation_bucket | same owner as orientation_deg | seed bucket; OSM axis reduction | JSON/D1/UI | Derived from OSM axis; legacy bucket not necessarily |
| orientation_src | same owner as orientation_deg | seed/manual/OSM stage | builder coverage, D1, loader tests | Only for the corresponding candidate |
| roof_type | curated; future candidates enriched | seed manual/CFBD, overrides; CFBD/ESPN blank fill | shared roofs, build/models/alerts, JSON/D1/UI, climate | Manual classifications not guaranteed |
| surface | curated; future candidates enriched | seed nflverse/CFBD; CFBD/ESPN blank fill | JSON/D1 | Source candidate only |
| capacity | enriched; 21 explicit manual cells curated | seed manual/CFBD, reviewed additions; CFBD/Wikidata blank fill | JSON/D1/UI | Machine candidates yes; manual no |
| year_built | enriched; 171 legacy/manual cells curated | seed legacy/manual/CFBD, reviewed additions; CFBD/Wikidata blank fill | JSON/D1/UI | Machine candidates yes; manual no |
| avg_wind_static | curated | seed legacy table/manual dome zero | loader wind fallback, build/JSON/D1 | No |
| wind_vol_static | curated | seed legacy/CFBD custom field | build, signals, fair confidence, JSON/D1/UI | No |
| wind_impact_static | curated | seed legacy table | JSON/D1 and drawer Wind Impact display | No; display reader means not dead |
| weakest_wind_effect | curated | seed legacy table | frozen v1 dir_multiplier, v2/build, calibration, JSON/D1/compass | No |
| avg_wind_sep | climatology-derived; differing/summary-missing cells curated | seed legacy CFB/manual; ERA5 blank fill | loader monthly wind -> build/model/weather wind_diff | Only summary matches; legacy differences not reproducible |
| avg_wind_oct | climatology-derived; differing/summary-missing cells curated | seed legacy CFB/manual; ERA5 blank fill | loader monthly wind -> build/model/weather wind_diff | Only summary matches |
| avg_wind_nov | climatology-derived; differing/summary-missing cells curated | seed legacy CFB/manual; ERA5 blank fill | loader monthly wind -> build/model/weather wind_diff | Only summary matches |
| avg_wind_dec | climatology-derived; differing/summary-missing cells curated | seed legacy CFB/manual; ERA5 blank fill | loader monthly wind -> build/model/weather wind_diff | Only summary matches |
| avg_wind_jan | climatology-derived; differing/summary-missing cells curated | reviewed additions; ERA5 blank fill | loader monthly wind -> build/model/weather wind_diff | Only summary matches |
| avg_temp_f | climatology-derived; differing/summary-missing cells curated | seed legacy/manual; ERA5 blank fill | Stadium/JSON/D1; resolve uses separate Team.avg_temp_f | Only summary matches; teams.csv unchanged |
| wikidata_qid | enriched | Wikidata match, reviewed additions | D1 export | With identical payload/matching only |
| osm_way_id | enriched | OSM selection, reviewed additions | D1 export | With identical geometry only |
| cfbd_venue_id | curated identity; new proposals enriched | seed CFBD; CFBD builder | loader numeric index, schedule, backtests, D1 | Source candidate yes; identity retained |
| espn_venue_id | curated identity; opt-in proposals enriched | seed/manual; opt-in ESPN builder | loader numeric index, ESPN schedule, D1 | Opt-in only; collisions still guarded by existing flag |
| nflverse_stadium_id | curated | seed/manual | loader index, scope, schedule/backtest, D1 | Validation only; builder does not assign |
| needs_review | enriched diagnostic; Highmark waiver curated | seed missing coordinates; OSM/orientation validation; override | loader contract/tests; builder report | New diagnostics yes; reviewed waiver no |
| elev_src | enriched metadata | elevation stage; curated fallback label | builder coverage report only; not a Stadium field | Candidate source label only |
| latlon_src | enriched metadata | OSM/CFBD stage; curated fallback label | builder coverage report only; not a Stadium field | Candidate source label only |
| review_note | enriched diagnostic/context | OSM/orientation validation, manual additions | builder report; not a Stadium field | Validation yes; historical human notes no |

```
Game(game_id, sport, season, week, kickoff_utc, kickoff_local, tz, home_id, away_id, stadium_id, neutral, roof_state, status, source)
Stadium(stadium_id, name, aliases[], city, state, country, lat, lon, elevation_m, timezone, orientation_deg, orientation_bucket, orientation_src, roof_type, surface, capacity, year_built, avg_wind_static, wind_vol_static, wind_impact_static, weakest_wind_effect, avg_wind_by_month{sep..jan}, avg_temp_f, wikidata_qid, osm_way_id, cfbd_venue_id, espn_venue_id, nflverse_stadium_id, needs_review)
Team(team_id, sport, name, short, home_stadium_id, avg_temp_f, conference, aliases[])
WeatherForecast(game_id, source, run_time, lead_hours, temp_fg, wind_fg, gust_fg, wind_dir_1h, wind_dir_2h, wind_dir_fg, wind_dir_deg, rain_fg_mm, precip_prob, wind_vol_fc, wind_p10, wind_p50, wind_p90, cross_mph, head_mph, model_disagreement, roof_state, hourly[] {t, temp, wind, gust, dir, precip, pop, p10, p90})
GameLine(sport, game_id, book, market, side, line: float|None, odds: int, prob_raw: float|None, is_main: bool, source_id, scraped_at, run_id)
Edge(game_id, book, market, side, line, odds, fair_line, fair_prob, vigfree_prob, edge_pts, edge_prob, confidence, tier in strong|edge|watch|none, model_version, ref_book, n_books)
Degradation(component, reason, severity, run_id, ts, outcome_code?, empty_book=false)
RunMeta(run_id, sport, season, week, git_sha, started_at, finished_at, stage_timings{}, counts{book:{market:n}}, baseline{}, degradations[], unresolved_names[], next_run_eta)
```

### 4.3 D1 schema — `site/worker/migrations/0001_init.sql`
```sql
CREATE TABLE IF NOT EXISTS stadiums (
  stadium_id TEXT PRIMARY KEY, name TEXT NOT NULL, city TEXT, state TEXT, country TEXT,
  lat REAL NOT NULL, lon REAL NOT NULL, elevation_m REAL, timezone TEXT,
  orientation_deg REAL, orientation_bucket TEXT, orientation_src TEXT,
  roof_type TEXT CHECK(roof_type IN ('open','dome','retractable')), surface TEXT,
  capacity INTEGER, year_built INTEGER,
  avg_wind_static REAL, wind_vol_static TEXT, wind_impact_static TEXT, weakest_wind_effect TEXT,
  avg_wind_sep REAL, avg_wind_oct REAL, avg_wind_nov REAL, avg_wind_dec REAL, avg_wind_jan REAL,
  avg_temp_f REAL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS teams (
  team_id TEXT PRIMARY KEY, sport TEXT NOT NULL, name TEXT NOT NULL, short TEXT,
  home_stadium_id TEXT REFERENCES stadiums(stadium_id), avg_temp_f REAL, conference TEXT, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS games (
  game_id TEXT PRIMARY KEY, sport TEXT NOT NULL, season INTEGER NOT NULL, week INTEGER NOT NULL,
  kickoff_utc TEXT NOT NULL, kickoff_local TEXT, tz TEXT,
  home_id TEXT NOT NULL, away_id TEXT NOT NULL, stadium_id TEXT, neutral INTEGER DEFAULT 0,
  roof_state TEXT, status TEXT, source TEXT, updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_games_week ON games(sport, season, week);
CREATE INDEX IF NOT EXISTS idx_games_kick ON games(kickoff_utc);

-- change-only: insert when any of wind/gust/temp/precip/pop/gs_fg moved vs last row for (game_id, source)
CREATE TABLE IF NOT EXISTS weather_history (
  game_id TEXT NOT NULL, source TEXT NOT NULL, fetched_at TEXT NOT NULL, run_id TEXT NOT NULL,
  lead_hours REAL, temp_f REAL, wind_mph REAL, gust_mph REAL, wind_dir_deg REAL, wind_dir TEXT,
  precip_mm REAL, precip_prob REAL, wind_vol REAL, wind_p10 REAL, wind_p90 REAL, cross_mph REAL, head_mph REAL,
  gs_fg REAL, away_fg REAL, gs_fg_v2 REAL, away_fg_v2 REAL, model_version TEXT,
  PRIMARY KEY (game_id, source, fetched_at)
);
CREATE INDEX IF NOT EXISTS idx_wx_game ON weather_history(game_id, fetched_at);

-- change-only: first row per (game_id, book, market, side) = opener
CREATE TABLE IF NOT EXISTS odds_history (
  scraped_at TEXT NOT NULL, game_id TEXT NOT NULL, book TEXT NOT NULL, market TEXT NOT NULL, side TEXT NOT NULL,
  line REAL, odds INTEGER, prob REAL, fair_line REAL, fair_prob REAL, edge_pts REAL, edge_prob REAL,
  is_main INTEGER DEFAULT 1, run_id TEXT NOT NULL,
  PRIMARY KEY (game_id, book, market, side, scraped_at)
);
CREATE INDEX IF NOT EXISTS idx_odds_game ON odds_history(game_id, market, scraped_at);
CREATE INDEX IF NOT EXISTS idx_odds_time ON odds_history(scraped_at);
CREATE INDEX IF NOT EXISTS idx_odds_book ON odds_history(book, scraped_at);

CREATE TABLE IF NOT EXISTS openers (
  game_id TEXT NOT NULL, book TEXT NOT NULL, market TEXT NOT NULL, side TEXT NOT NULL,
  line REAL, odds INTEGER, seen_at TEXT NOT NULL, run_id TEXT NOT NULL,
  PRIMARY KEY (game_id, book, market, side)
);
CREATE TABLE IF NOT EXISTS closings (
  game_id TEXT NOT NULL, book TEXT NOT NULL, market TEXT NOT NULL, side TEXT NOT NULL,
  line REAL, odds INTEGER, scraped_at TEXT NOT NULL, kickoff_utc TEXT NOT NULL, frozen_at TEXT NOT NULL,
  PRIMARY KEY (game_id, book, market, side)
);
```
`0002_alerts.sql`:
```sql
CREATE TABLE IF NOT EXISTS alerts (
  alert_key TEXT PRIMARY KEY, family TEXT NOT NULL, game_id TEXT, sport TEXT, season INTEGER, week INTEGER,
  market TEXT, side TEXT, book TEXT, tier TEXT, model_version TEXT,
  first_sent_at TEXT NOT NULL, last_sent_at TEXT NOT NULL, sends INTEGER DEFAULT 1,
  first_line REAL, first_odds INTEGER, first_fair REAL, first_edge REAL,
  last_line REAL, last_odds INTEGER, last_fair REAL, last_edge REAL,
  closing_line REAL, clv_pts REAL, status TEXT CHECK(status IN ('open','closed','settled')), run_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_alerts_week ON alerts(sport, season, week);
CREATE INDEX IF NOT EXISTS idx_alerts_game ON alerts(game_id);
```
`0003_runs.sql`:
```sql
CREATE TABLE IF NOT EXISTS runs (
  run_id TEXT PRIMARY KEY, sport TEXT, season INTEGER, week INTEGER, git_sha TEXT, scope TEXT,
  started_at TEXT, finished_at TEXT, duration_s REAL, status TEXT,
  stage_timings_json TEXT, counts_json TEXT, degradations_json TEXT, unresolved_json TEXT,
  n_games INTEGER, n_lines INTEGER, n_alerts INTEGER
);
CREATE TABLE IF NOT EXISTS stadium_results (
  stadium_id TEXT NOT NULL, sport TEXT NOT NULL, season INTEGER NOT NULL,
  under_w INTEGER, under_l INTEGER, under_p INTEGER, roi REAL, n INTEGER, updated_at TEXT,
  PRIMARY KEY (stadium_id, sport, season)
);
```
All pipeline writes: `INSERT OR IGNORE` (history/alerts-first-send) or `INSERT ... ON CONFLICT(pk) DO UPDATE` (games, stadiums, teams, openers, alerts updates, runs). Opener upserts preserve immutable first-seen rows in normal operation while allowing CFB total baselines to settle at T−6. Statements chunked ≤100 rows, ≤100 KB each.

## 5. R2 layout and JSON payloads

Prefix `board/` (served via Worker `/data/<name>.json`, `cache-control: no-store`). Each payload embeds `meta` `{run_id, last_updated, season, week, sport_counts, git_sha, model_version, next_run_eta, degradations[]}`.

| Object | Content |
|---|---|
| `board/meta.json` | RunMeta + `books: {book: {count, baseline, status: green|amber|red, last_ok}}`; pushed LAST |
| `board/games_nfl.json`, `board/games_cfb.json` | `[GameCard]` (below) |
| `board/board.json` | combined slim table rows for the Table view |
| `board/history.json` | `{"<game_id>|<market>|<side>|<book>": [[ts, line, odds], ...]}` change-only, HISTORY_CAP=120 |
| `board/wx_history.json` | `{"<game_id>": [[ts, lead_h, wind, gust, temp, precip, pop, gs_fg], ...]}` change-only |
| `board/alerts_feed.json` | last 200 sent alerts `{alert_key, family, tier, game_id, text_html, sent_at, clv_pts}` — shared keys with Telegram |
| `board/backtest.json` | weekly bet audit + season backtest (Phase 6): `{meta {...}, postmortem {methodology, latest {window, summary, bets}, season {summary, by_week/by_sport/by_tier/by_book/by_model, bets}}, grid [118 legacy buckets + current/legacy results], stadium_results, stadium_results_legacy, games, alerts_clv}`. Each post-mortem bet is the first actionable alert per game/market/side and preserves that price/edge, its exact same-book close/CLV, result/units, and first/final/historical-model weather; later book repeats stay in the raw CLV audit instead of inflating the bet count. The Backtest tab opens on the weekly post-mortem and keeps the legacy grid as a separate section. |
| `board/status.json` | last 20 runs (from D1 runs) + current degradations + unresolved names + counts vs baseline |
| state: `board/openers.json`, `board/history.json`, `board/wx_history.json`, `board/archive_last.json`, `board/wx_last.json`, `board/alerts.json`, `board/scrape_baseline.json`, `board/telegram_state.json`, `board/cf_heartbeat.json`, `board/closings.json` | every state file: `{"schema_version": N, "run_id": ..., ...}` |
| `raw/{sport}/{run_id}/{source}.json` + `raw/{sport}/{run_id}/manifest.json` | verbatim captures; manifest `{source: {sha256, bytes, fetched_at, url}}`; expired after 10 days by an R2 lifecycle rule |
| `snapshots/{sport}/{season}/{week}/{run_id}.json` | full GameCard list per run (backtest input) |

`Game.__post_init__` normalizes schedule status once using `utils/game_status.py`.
`status` remains the original text; additive `status_code` is one of `scheduled`,
`tbd`, `live`, `final`, `postponed`, `cancelled`, `suspended`, `unknown`, `unspecified`.
`bettable_before_kickoff` is the Python eligibility predicate. Each JS runtime
has a `game-status.js` helper; only these helpers interpret old snapshot text
when `status_code` is absent. TBD/unknown remain eligible with a future kickoff.
Display badges and evidence-confirmed CLEAR retain their distinct policies.
See `docs/BOUNDARY_TYPES.md` for the status-filter audit and drift fixes.

**GameCard**:
```
{game_id, sport, season, week, kickoff_utc, kickoff_local, tz, date_label 'SUN 11/09', time_label '01:00 PM',
 home {team_id, name, short}, away {...}, neutral, status, status_code,
 stadium {stadium_id, name, lat, lon, orient_deg, orient, roof_type, roof_state, elevation_m, year_built,
          wind_vol_static, wind_impact_static, weakest_wind_effect, avg_wind, avg_wind_month},
 travel_alt, home_temp, away_temp,
 weather {temp_fg, wind_fg, gust_fg, wind_dir_1h, wind_dir_2h, wind_dir_fg, wind_dir_deg, rain_fg, precip_prob,
          precip_prob_ens, wind_vol_fc, wind_p10, wind_p90, wind_diff, cross_mph, head_mph, source, lead_hours, fetched_at,
          point_stage, point_source_updated_at {nws}, point_aged, retained, retained_from, retained_reason,
           ensemble_status, ensemble_eligible, ensemble_screen_reasons[], ensemble_models[], ensemble_members,
          ensemble_fetched_at {ifs, gefs}, ensemble_source_versions {ifs, gefs}, ensemble_cached_sources[], ensemble_aged_sources[],
          wind_fg_raw, temp_fg_raw, blend_w, climo_wind, climo_temp,   (climatology shrinkage, §6: *_fg are BLENDED)
          models [{id, label, temp_f, wind_mph, rain_mm, wind_dir_deg}],
          signal_source, signal_temp_f, signal_wind_mph, signal_rain_mm, signal_wind_dir_deg,
          ecmwf_apart, ecmwf_apart_fields,
          hourly [{t, temp, wind, gust, dir, precip, pop, p10, p90}]  (kickoff-1h .. kickoff+4h)},
 impact {v1 {gs_fg_pct, away_fg_pct, components {wind, cold, heat, rain, alt, heat_away, cold_away}},
         v2 {...same + w_eff, dir_mult, conf}, model_version},
 signal {nfl|cfb label, color, size, drivers [wind|rain|temperature|altitude_warmth],
         flags [CFB Wind|NFL Wind|Heat|Alt+Heat], dow_base},
 process {version, forecast_source, temp_f, wind_mph, rain_mm, wind_dir_deg, temp_gate, temp_gate_max_f, temp_ok, wind_band, rain_tier,
          rain_agreement, cross_mph, head_mph, crosswind_factor, ecmwf_apart, ecmwf_apart_fields,
          under_prob_open, under_prob_now, under_prob_price_move, line_open, line_now, line_prob_move,
          line_open_missing, under_prob_move, book_adverse_max, under_prob_basis, price_gate_max, price_blocked,
          candidate, watch, alert, ecmwf_missing, rain_partner, rain_partner_mm, ecmwf_mm, books,
          decision_version, evaluated_at, eligible, ineligible_reasons,
          discovery_state, discovery_reasons,
          display_label, display_color, display_muted, flags, alert_label,
          price_gate_passed,
          thresholds {temp_max_f, temp_gate, wind_watch_mph, wind_flag_mph, rain_ignore_mm,
                      rain_watch_mm, rain_signal_mm, rain_agree_tol_mm, under_prob_move_max,
                      cfb_open_spread_max, heat_temp_f, home_temp_max_f,
                      altitude_m, alt_temp_f, ecmwf_lead_h, cfb_high_wind_mph,
                      nfl_high_temp_min_f, nfl_high_temp_max_f, cfb_very_high_temp_max_f,
                      severity_temp_max_f}},   (docs/PROCESS_SPEC.md; v1 impact inputs are unchanged)
 odds {<book>: {spread {home_line, home_odds, away_odds, open_line, open_odds, updated_at},
                  total  {line, over, under, open_line, open_under, updated_at, expires_at?, source_updated_at?,
                          open_ts?, open_target_ts?, open_basis?,
                          last_observed? {line, under, updated_at, source_updated_at, expires_at,
                                          status current|stale|expired|unavailable|unknown}},
                ml     {home, away, open_home, open_away}}},
 consensus {spread_open, spread_now, spread_src, total_open, total_now, move_s, move_t, ref_book, n_books, thin,
            spread_n_books, spread_thin, total_n_books, total_thin, total_open_ts?, total_open_target_ts?, total_open_basis?},
 fair {priced_at (ISO UTC pricing clock), my_total, my_spread, fair_total, fair_spread, fair_total_v2, fair_spread_v2, confidence, weather_driven,
       edges [Edge...], best_total, best_spread},
 total_prices {method, model_version, fair_total, best_under, best_over,
               quotes [{book, side, line, odds, cost_prob, fair_cost, win_prob, push_prob, loss_prob, ev_roi, updated_at}]},
 fresh_odds? {status, request_id, checked_at, expires_at, selected_line, quotes_checked,
              markets_not_checked, provider_results} (direct public-depth response only),
 alerts [alert_key...], run_id}
```

## 6. Weather stack

Clients in `pipeline/weather/openmeteo.py` and `nws.py`; all raw responses captured (§1.3).

When the final point lacks temperature, wind or rainfall, `weather/retention.py`
can restore the whole last usable forecast from `wx_last.json` v2's
`forecasts[game_id] = {identity, forecast}`. The identity pins kickoff, stadium,
coordinates, orientation and roof type; roof state must still match. The full
WeatherForecast payload preserves hourly/model/ensemble fields and original
fetch/source clocks, without reblending or mixing new partial fields. v1
change-detection arrays remain in `last`; `state.migrate(..., "wx_last")` adds
an empty `forecasts` map, so legacy points cannot be retained until a complete
new observation is saved. Failed/retained/aged points never replace that snapshot.
`WEATHER_RETENTION_MAX_AGE_H = 12` bounds display retention from the original
fetch, bridging roughly two six-hour model cycles while limiting drift in a
7–10 day forecast. Missing history, changed identity or an expired snapshot
keeps the existing incomplete-forecast behavior. Each sport reports one retained
count instead of per-game final incomplete warnings. The card adds `retained`,
`retained_from` and `retained_reason` (`source_unavailable` / `incomplete_point`),
and forces `point_aged = true`. The shared process decision makes retained or
aged points unknown, clears candidate/watch/alert and flags, and uses
`forecast_retained` / `forecast_aged`; retained points are display-only even
inside the existing three-hour CLEAR evidence limit (`ALERT_FORECAST_MAX_AGE_H`).
CLEAR refuses retained evidence before roof/spread invalidation. Retention never
appends weather history, D1 weather deltas or obslog forecast observations, and
never refreshes its saved clock. Table and drawer show the original time/age and
reason using the existing muted/stale presentation; older cards render unchanged.

- **Forecast** `https://api.open-meteo.com/v1/forecast` — `models=ncep_nbm_conus,ncep_hrrr_conus,ncep_gfs_seamless,ecmwf_ifs025,ecmwf_aifs025_single`, `hourly=temperature_2m,precipitation,precipitation_probability,wind_speed_10m,wind_gusts_10m,wind_direction_10m`, `wind_speed_unit=mph&temperature_unit=fahrenheit&precipitation_unit=mm`, `timezone=UTC`, `start_hour/end_hour` = kickoff−1h .. kickoff+4h UTC, batched `latitude=a,b,..&longitude=..` ≤50 points/call. International venues: `best_match,ecmwf_ifs025,ecmwf_aifs025_single` since CONUS models return null. ECMWF **AIFS** (data-driven, 0.25°, 15 d) is the `ecmwf_aifs025_single` id (the bare `ecmwf_aifs025` id answers with nulls); it is 6-hourly and Open-Meteo interpolates it to hourly; it has temp / wind / dir / precip but **no gusts and no PoP**.
- **ECMWF Open Data fallback** (`weather/ecmwf_opendata.py`, `weather/ecmwf_fallback.py`) runs when that call errors, returns HTTP 429, or the ECMWF window is empty or older than 18 h / one published cycle. `ECMWF_OPENDATA_FALLBACK=force` (build `--ecmwf-opendata force`, workflow input `ecmwf_opendata`) skips the Open-Meteo ECMWF fields; `off` disables the mirrors. IFS (`ecmwf_ifs025`: 2t, 10u/10v, tp, gust as `10fg` or `10fg3` for steps 93–144 h) and AIFS (`ecmwf_aifs025_single`: 2t, 10u/10v, tp; no gust in the open catalogue) are sampled at the stadiums and interpolated to the same hourly F / mph / mm rows. IFS 06/18 UTC open-data runs stop at 144 h; hours past that are taken from the previous 00/12 UTC run (to 360 h) and cached separately. IFS ensemble members (`ecmwf_ifs025_ensemble`, control + member01–50) use the same path when the member pull fails. Since IFS cycle 50r1 (2026-05-12) the control is `oper`/`fc` (`enfo`/`cf` index entries are gone) and perturbed members are `enfo`/`pf` inside `enfo-ef` files; a missing step uses the nearest published step within 6 h, and if neither product exists the fallback logs and leaves the Open-Meteo ensemble. One GRIB subset per model run, steps limited to kickoff windows inside 168 h (`ECMWF_OD_MAX_LEAD_H`), decoded one message at a time and removed from disk. Sampled fields are cached under `data/cache/ecmwf/samples/` (not committed) and reused for every game in the process. The BetOnline publish job sets `ECMWF_OD_CACHE_ONLY=1` and does not download GRIB. The session time budget counts active fetch time, so odds scraping between NFL and CFB does not starve the second sport. `meta.ecmwf_opendata` and `weather.ecmwf_source` record `ecmwf-opendata` plus the CC BY 4.0 attribution. Mirrors are AWS, then Azure, then data.ecmwf.int.
- **Two-stage screening (draft)** first retrieves free NWS raw grid wind/temperature/QPF for CONUS games inside seven days. The required six display hours must have finite values, and the original NWS `updateTime` must be no more than 12 hours old; this age cap is an engineering policy. Persist the geographic grid lookup in `data/state/nws_points.json`; forecast grids are checked afresh each ordinary run. NWS interval QPF is distributed over its valid interval as a screening estimate. Locations with missing, aged or uncovered grids request only wind, temperature and precipitation from the existing five deterministic CONUS models (three international models). Only first-pass near-signal or incomplete-point candidates request the detailed stack. Global candidates with a complete same-run lean response and identical model set request only gust/direction/PoP. Keep signal values and the original oldest receipt; `refined_split_fields` and the raw handoff detail receipt identify the separate acquisition. A single provider cycle across those two requests is not guaranteed. NWS-only or incomplete global candidates still request all fields. Benign games retain NWS or the lean global points with explicit `point_stage`, original NWS issue time and `point_aged`; their point values and auxiliary fields can differ from the former always-detailed board.
- **Selective full-member ensemble (draft)** `https://ensemble-api.open-meteo.com/v1/ensemble` requests IFS (`ecmwf_ifs025`, 51 members) and seamless GEFS (`gfs_seamless`, 31 members) separately for each selected location, with `hourly=wind_speed_10m,wind_gusts_10m,precipitation`. Both screens sample sustained wind against the 15 mph flag for NFL and CFB. The optional temperature gate is off by default, so a warm windy hour can be sampled; when the gate is on, temperature is applied with that league's max. Fixed engineering buffers are 4 mph wind / 5 F temperature before detail and 3 mph wind / 2 F temperature after detail. The wind buffer is measured down from 15 mph, so the 3 mph buffer still reaches the 12 mph watch. The temperature buffer applies only when that league's temperature gate is on. Game-window rain sampling stays at 1.5 mm, the old 0.5 mm buffer under a >2 mm total, and does not use the 5 mm betting ignore floor; sampled rain is not an alert. Any complete model window with at least 0.25 mm rain also selects to catch demonstrated dry-primary/wet-alternative rain-tail cases. These margins are not calibrated probability bounds and do not guarantee discovery of every member tail. CFB captures odds before weather and uses the same current consensus opening spread as its signal model: a known absolute opener above 10 skips detail/members with `not_sampled_ineligible_signal`; missing/nonfinite openers remain conservative. Persisted active edge notifications always select, including otherwise disqualified games. Incomplete/stale point inputs request detail, then explicitly report `not_sampled_point_unavailable` if still unusable; inactive confirmed closed roofs skip. Reevaluate each ordinary refresh; no location-count cap or mean/spread fallback. Pure heat/altitude signals remain point-based unless already active. The pooled member estimator is unchanged.
- **Member reuse** stores raw members and their original per-hour retrieval timestamps in `ensemble_cache.json`, keyed by source/request/units/parser signature, requested coordinates, covered hours and verified provider versions. IFS checks `ecmwf_ifs025_ensemble`; seamless GEFS checks both `ncep_gefs025` and `ncep_gefs05`. Metadata must be settled and stable before/after retrieval or reuse. Active games and games within 72 hours refetch changed versions or explicitly degrade. Distant inactive games may reuse covered raw members from an older verified version for less than 12 hours since the oldest required-hour receipt. Keep the original per-hour timestamps and source versions; `ensemble_aged_sources` identifies older sources and `aged_members` labels otherwise complete older coverage. Current dataset metadata must also be initialized no more than 18 hours ago; reused older dataset metadata is capped at 30 hours, with unknown/future ages rejected. These are dataset metadata ages; short-run IFS and seamless GEFS can retain older forecast hours, so they are not guarantees for each member-hour initialization. The UI labels this as dataset initialization. Fresh provider metadata is still checked before and after reuse; unverified/changing metadata degrades rather than pretending the old source is current. This policy can delay new distant-game member tails by up to 12 hours, while point screening stays fresh. Recompute merged forecasts and climatology weights at the current clock. Same-workflow raw point handoff requires matching run ID, attempt, commit and game/venue identity within 30 minutes; ordinary runs never reuse it.
- **Source checks within a build** may reuse a stable before/after provider metadata pair for less than 60 seconds, only when every required member hour is already covered by the verified raw cache. Bind the check to the same `RunContext` run ID, commit and request/parser signature; reapply metadata validity and age rules at reuse. This check is memory-only and is never inherited through R2 or the point handoff. Record the original verification timestamp and source versions in the raw capture and an informational degradation. Original member receipts and aged-source labels remain intact. Any missing location/hour, expired or invalid check, or new member retrieval requires fresh network checks before and after. A provider update can be observed up to 60 seconds later on this cache-only path; the timestamp is not relabeled as a new verification. This avoids repeating successfully verified NFL source checks during the following CFB stage when the metadata service has a transient TLS timeout.
- **Quota** accounts for every model/member/variable and every retry in a shared NFL/CFB budget: 500 weighted calls/minute, 4500/hour. Adaptive batches use remaining minute headroom, up to 32 IFS, 50 GEFS or 20 combined locations for short windows; all locations remain attempted. Provider minute cooldowns wait; hour/day/unknown limits fail locally and preserve successful batches. This pacing does not reduce daily request weight. At the 2-hour Worker cadence the measured both-league bill is about 280 weighted calls on an early-week board and about 620 on a heavy Saturday board once GEFS is included; with the member cache holding, a day projects to about 1,500–3,700 against the published 10,000/day free tier (`docs/notes/refresh-cadence.md`). Cold-job runtime remains a promotion gate.
- **NWS** `https://api.weather.gov/points/{lat},{lon}` (cached in `data/state/nws_points.json`) → `/gridpoints/{wfo}/{x},{y}` raw grid; expand `validTime` ISO8601 durations; read `uom` per field; User-Agent `football-weather-board/1.0`; retry 3× on 5xx; horizon ≤7.5 d. Used as fallback and as independent gust/PoP second opinion.
- **Backtest sources**: `historical-forecast-api.open-meteo.com` (HRRR from 2018, NBM from 2024-10) as actuals; `previous-runs-api.open-meteo.com` `_previous_day1..7` as lead-N forecasts; `archive-api` ERA5 for climatology (`stadiums/climatology.py`).

- **Telegram stadium history**: read-only `backtest/wind-history-v1.json` in R2 supplements the current `board/backtest.json` game rows. Export once with `python -m scripts.export_wind_history --output data/backtest/wind-history-v1.json` from the retained `data/backtest/` caches produced by `backtest/historical-replay` commit `0a3dd68`; upload that JSON to the R2 key, never Git. The exporter verifies closing grades, resolves venues by archived schedule game/venue IDs (not ambiguous names or current home-stadium assumptions), and records source hashes and excluded counts. Forecast records apply the existing NFL/CFB Wind rules to 2024–25 closing forecasts plus current-season games. A separate descriptive record uses 2015–24 ERA5 actual wind ≥15 mph and closing totals; it is not a historical forecast betting record. Records include W–L–P, sample size and seasons; missing archive coverage is explicit. Normal refreshes only read this archive, so weekly backtests cannot overwrite it.
- **Stitching** (`weather/merge.py`), stamped per row as `source` + `lead_hours`:
  - lead ≤18 h (≤48 h when a synoptic HRRR run covers the window): wind/gust/temp/precip from HRRR; PoP from NBM. `source=hrrr`.
  - 18 h < lead ≤ 48 h: wind mean/temp/PoP/precip mm from NBM; gusts from GFS (NBM lacks gusts). `source=nbm`.
  - 48 h < lead ≤ 7 d (`forecast_blend.medium_range_start_h`, default 168): NBM first; whatever NBM lacks (gusts, nulls) comes from the medium-range blend instead of a single model. `source=nbm`.
  - lead > 7 d: **medium range** = weighted mean of {AIFS, IFS, GFS} with `forecast_blend.medium_range_weights` (default aifs 0.4 / ifs 0.35 / gfs 0.25). Per field, members with a null drop out of that field's mean (AIFS has no gusts/PoP → gusts = IFS+GFS), so a missing member never zeroes a field; direction is the weighted vector mean. `source=medium:aifs+ifs+gfs` (members that covered the window); Degradation(info, `low_confidence`).
  - The process screen (`docs/PROCESS_SPEC.md`) does not replace this stitch. Past 48 h its signal-driving forecast is ECMWF (IFS, AIFS fills a missing field) stored as `signal_*` next to the stitched `*_fg` values v1 still consumes. `PROCESS_ECMWF_FIRST=0` keeps the signal on the stitch.
  - NWS replaces any null field ≤7 d (`+nws` suffix when it supplied wind); if Open-Meteo fails entirely → NWS-only + Degradation(warn).
  - `model_disagreement = max−min` of deterministic model wind means (AIFS is a member).
- **Climatology shrinkage** (`weather/climatology_blend.py`, applied in `merge.build_forecast` after the window means): `blend(forecast, climo, lead_hours, kind) = w(lead)·forecast + (1−w)·climo`, curves per kind (`wind` — gusts share it — / `temp` / `rain_prob`) from `data/calibration.json` `forecast_blend.weights`: w = 1 for lead ≤ `full_h` (48), linear to `floor` at `floor_h` (168) — or piecewise-linear through fitted `points [[lead_h, w], …]` — held beyond. Defaults until fitted: floors wind 0.45 / temp 0.7 / rain_prob 0.5; `scripts/fit_forecast_blend.py` fits them (previous-runs day-1..7 forecasts vs ERA5 actuals, MAE-optimal shrinkage, pooled over ~40 stadiums, Sep–Dec 2024+2025) and writes `weights` + `fit` stats. Blended: `wind_fg`, `gust_fg`, `temp_fg`, `precip_prob` and the ensemble `wind_p10/p50/p90` (→ `wind_vol_fc`); rain AMOUNT is never blended. `wind_fg`/`temp_fg`/`rain_fg` stay the values impact/signals consume; `wind_fg_raw`, `temp_fg_raw`, `blend_w` (wind weight), `climo_wind`, `climo_temp` are emitted beside them. Base rate = `data/climatology.csv` cell for stadium × ISO week × 6-h solar-time bin (`round(lon/15)` h offset; bins 00-06/06-12/12-18/18-24) of kickoff+1h: mean/P10/P50/P90 wind and temp, gust mean/P90, hourly ≥1 mm rain frequency; built by `stadiums/climatology.py` from ONE hourly ERA5 request per stadium (2015-01-01..2024-12-31, Aug–Jan cells only, 1.5 s throttle, raw cached under `--cache-dir`). The same csv keeps the legacy per-stadium summary row (`avg_wind_sep..jan`, `avg_temp_f`; written last per stadium so last-row-wins readers keep working). The cell is found by `stadium_id` or the nearest stadium (≤0.3°) to the Open-Meteo coordinates; no cell → `blend_w=1` + Degradation(info).
- **Aggregation window**: v1 legacy fields = mean of the 3 hourly samples at kickoff hour, +1h, +2h (matches old wind_fg arithmetic); `wind_dir_1h/2h` = 16-pt compass of hour 1/2; `wind_dir_fg` = compass of vector-mean direction; `rain_fg` = sum of mm over the same 3 hours.
- **Roof**: `pipeline/stadiums/roofs.py` is shared by stadium resolution, weather merge, both impact models, board cards and alert eligibility. Fixed construction wins over conflicting schedule metadata (`dome` or `outdoors`). Retractable roofs require an explicit per-game `open` state for weather eligibility; missing state or generic `outdoors` remains unknown, never inferred from the forecast. Domes, closed roofs and unknown retractable roofs suppress all weather signals/flags and game-site/away-temperature impact components. Outside forecasts remain available for display; altitude effects remain independent. Unknown roof state remains null (not falsely reported as closed). Telegram reads the published exposure decision, using the shared Python fallback for historical cards without one; CLEAR separately rechecks current roof evidence. This policy applies equally to NFL, college and neutral venues. SoFi retains its existing covered-field classification despite its open sides.
- **Components**: `cross_mph = |wind_fg · sin(wind_dir_deg − orientation_deg)|`, `head_mph = |wind_fg · cos(...)|`.

## 7. Edge model spec (`pipeline/model/`)

### 7.1 v1 — exact reproduction (alert model). Constants in `model/config.py`
```
WIND_TIERS = [(25.0, 10.0), (17.0, 6.5), (15.0, 3.5), (12.0, 2.0)]   # first match, descending
COLD_BASE_F = 30.0; COLD_PER_F = 0.125
HEAT_BASE_F = 80.0; HEAT_PER_F = 0.125
RAIN_TIERS_MM = [(12.0, 6.5), (6.0, 3.0), (1.0, 1.5)]; RAIN_TIER_STRICT_MM = {12.0, 1.0}
RAIN_SUPPRESS_MONTHS = {9}          # keyed on the RUN month (generator clock), not the game month
HEAT_AWAY_DELTA_F = 10.0; HEAT_AWAY_CUTOFF_F = {"cfb": 54.0}
COLD_AWAY_BASE_F = 32.0; COLD_AWAY_AWAY_TEMP_MIN_F = {"nfl": 60.0, "cfb": 65.0}
ALT_TIERS_M = {"nfl": [(1283, 3.5), (900, 2.0)], "cfb": [(1000, 3.5)]}
CFB_ALT2_C = 2.0; CFB_ALT2_TRAVEL_MIN_M = 700.0; CFB_ALT2_HOME_ELEV_MIN_M = 1100.0
```
```
wind_c  = tier(wind_fg)                       cold_c = max(0, 30 - temp_fg) * 0.125
heat_c  = max(0, temp_fg - 80) * 0.125        rain_c = 0 if RUN month in RAIN_SUPPRESS_MONTHS else rain tiers (>1 / >=6 / >12)
gs_fg_pct = -(wind_c + cold_c + heat_c + rain_c)          # 0 when roof_state closed/dome
heat_away = heat_c if temp_fg > 80 and home_temp - away_temp >= 10   # NFL every era; CFB pre-2024-09-27
            (CFB from 2024-09-27 on: away_temp < 54 instead of the delta)
cold_away = max(0, 32 - temp_fg) * 0.125 if temp_fg < 32 and away_temp >= floor  # nfl 60 (65 pre-2026), cfb 65
alt_c     = tier(travel_alt_m, ALT_TIERS_M[sport]); CFB adds 2.0 if travel_alt >= 700 and home_elev >= 1100
away_fg_pct = -max(heat_away + cold_away, alt_c)   # NFL;  CFB sums: -(alt_c + heat_away + cold_away)
```
Era switches (2024-09-27 CFB heat_away, 2026-01 NFL cold_away floor) live only in the
golden replay via ``compute_impact_v1(..., era_date=...)``; live code always runs the
current-era rules.
Historical NFL fixtures store fractions (`gs_fg=-0.035`); CFB fixtures store percent. Golden test: `tests/fixtures/golden_v1.parquet` (~43.7k rows from git history via the retired extraction script, carrying `run_month`/`commit_date`/`home_elev` for the era-aware replay) — mismatches logged with row + component diff; test asserts ≥99.5% exact match (within each file's storage rounding: NFL 5-dp fractions, CFB 2-dp) and prints boundary mismatches (rain ≈6.0, heat-away delta 8.31–11.37, alt intervals, CFB 1-dp wind/rain tier edges) rather than failing on them. The expected residue (~150 rows) is CFB `wind_fg` stored at 1 dp exactly on a tier threshold — irreducible from the stored files.

### 7.2 Legacy derived columns (CFB) — `model/fair.py`
`fair.my_total = ref_total*(1+gs_fg_pct/100)`; `fair.edge_legacy = (current_total−my_total)/my_total`; `fair.my_spread = ref_spread*(1+away_fg_pct/100)`; `fair.edge_s_legacy = ref_spread−my_spread`. These published values remain computed by `pipeline.model.fair.legacy_derived` and serialized by `json_out.fair_block`. Reference total for the comparison is FanDuel for CFB and BetOnline for NFL, with per-market consensus fallback. `build_record` supplies `stadium.avg_wind`, `stadium.avg_wind_month` and the baseline for `weather.wind_diff`; published date/time labels still use `utils.timeutil`. The `counts.legacy` key is retained for JSON compatibility and counts cards. No file export is involved.

### 7.3 Consensus / fair / edges (improvement)
- Devig per book per market via multiplicative normalization of the two sides (`american_to_prob`, copied from golf). Exchanges (Kalshi/Novig/ProphetX) use `prob_raw` directly.
- **Consensus TOTAL** = weighted median of main lines with `BOOK_WEIGHTS = {pinnacle:3, betonline:2, fanduel:1, draftkings:1, kalshi:1, novig:1, prophetx:0.75}` (polymarket_us uses the 0.5 default). BetCris is not in the median. `n_books<2 ⇒ thin=True` (no edges, no alerts), and BetCris does not count toward that two. Consensus prob at that line = weighted mean of devigged probs after moving each pricing book to the consensus line via pts→prob. For CFB only, the displayed per-book and consensus total "open" baseline is the line in force at kickoff−6 days (normally the prior Sunday for a Saturday game): last change-point at or before T−6, falling back to the earliest later observation when collection started late. It is recomputed from `history.json` and upserted to D1; spread openers and all NFL openers remain first-seen.
- **Consensus SPREAD** = simple average of the BetOnline and Pinnacle home main lines (`SPREAD_CONSENSUS_BOOKS`), using whichever of the two are posted, rounded to 2 dp; `consensus.spread_src` lists the members used in canonical order (`"bol+pin"`, `"pin"`, …). When neither has a spread the weighted-median rule above applies and `spread_src="fallback"`. BetCris is not a member. The consensus spread OPENER is the same average over those books' recorded openers (fallback: the stored `book='consensus'` opener). An opener already frozen with BetCris in its members stays set-once; live `spread_now` does not include BetCris, so `move_s` can change once against that frozen baseline. This is THE spread everywhere: `consensus.spread_now/spread_open`, the Table SPREAD column, map popup / drawer header, alert context lines, and a change-only `book='consensus'|market='spread'|side='home'` series in `history.json` / D1 `odds_history` (so the drawer chart and CLV closings track it). `n_books`/`thin`/consensus prob are computed over every pricing book posting a spread. BetCris is excluded from all three.
- **pts→prob**: totals `PTS_PROB_TOTAL = {"nfl": 0.026, "cfb": 0.020}` per point; spreads key-number-aware table `SPREAD_KEY_PROB["nfl"] = {0.5:.02,1:.015,1.5:.02,2:.02,2.5:.03,3:.095,3.5:.03,4:.02,...,6:.04,7:.075,...,10:.045,14:.04}` (cumulative half-point values from `data/calibration.json`, defaults shipped); CFB flatter table.
- **Fair line** v1: `fair_total = consensus_total * (1 + gs_fg/100)`; `fair_spread = consensus_spread * (1 + away_fg/100)` (sign: home-relative). v2 uses v2 components (§7.5).
- **Per (game, book, market, side)**: `edge_pts = signed(fair_line − book_line)` (positive means the side is favorable: under when book total > fair, over when book total < fair, home when book gives home more points than fair, etc.); `edge_prob = fair_prob(side at book line) − vigfree_prob(side)`; `best_book` per market/side.
- **Confidence** `conf = clamp(0,1, 1 − 0.5·min(1, wind_vol_fc/15) − 0.3·min(1, model_disagreement/8) − 0.2·min(1, max(0, lead_hours−36)/(168−36)))`; v1 uses `wind_vol_static` mapped {low:.2, mid:.5, high:.75, very high:1.0}·15 when ensemble missing.
- **Tier**: `strong` if edge_pts ≥ STRONG[sport][market] and conf ≥ 0.5; `edge` if ≥ EDGE[sport][market] and (conf ≥ 0.5 or lead ≤ 36 h) and edge_prob ≥ 0.03; `watch` if ≥ 0.6·EDGE (map only, never alerted); else none. `EDGE = {nfl:{total:1.5, spread:1.0}, cfb:{total:2.5, spread:1.5}}`, `STRONG = {nfl:{total:2.5, spread:1.5}, cfb:{total:4.0, spread:2.5}}`. Weather-driven requirement: `gs_fg ≤ −3.5` or `rain_c > 0` or `away_fg ≤ −2.0` (v1 percent).
- **CLV** (`model/clv.py`): at first run after kickoff, freeze `closings` = last `odds_history` row before `kickoff_utc` per key; `clv_pts = signed(closing_line − alert.first_line)` in the alerted side's favor; written to `alerts.clv_pts`. Tuesday's post-mortem combines CLV with results and weather verification.

### 7.4 Signals (`model/signals.py`, ported from pages/*)
- The under screen (discovery, Telegram, wind flags) is `docs/PROCESS_SPEC.md`: both sports, sustained wind `≥ 15` mph is the flag, `12` mph up to `15` is a display watch and not a flag, heavy rain only at `≥ 23` mm with ECMWF plus another model agreeing. Temperature is informational unless the optional gate is on (`PROCESS_TEMP_GATE`, default off; 65°F is the default threshold). v1 impact tiers are not this gate. `wind_vol` is still forced 'Low' when wind_fg<11.99. `wind_diff = wind_fg − avg_wind`.
- NFL severity, highest tier first: `wind_fg>15 and 32≤temp_fg≤45` → High/purple/40; `wind_fg>15 and temp_fg<65` → Mid/orange/25; heavy rain `≥ 23` mm, or sustained wind `≥ 15` that is not already Mid/High, → Low/blue/15; else No/green/7. A warm flag is Low while the temperature gate is off. Exactly 15 mph is Low, not Mid.
- CFB: every weather signal first requires `|consensus.spread_open|≤10`; a missing or wider opening spread is No Impact. Wind eligibility is sustained wind `≥ 15` mph. Temperature does not block unless the optional CFB gate is on. It guarantees at least Low (Wind). Severity stays at the historical boundary: wind `> 21.5` with temp `< 65` is High, and wind `> 21.5` with temp `< 50` is Very High, so a warm flag stays Low. Mid (orange,25): travel_alt>800 & temp>75; Low rain: rain `≥ 23` mm; Low heat: temp>80 & home_temp<57 & away_temp<57. Low rain is black, Low heat red, Low wind blue; No is green (7). Heat and altitude are not under-screen alerts.
- Combined flags: every CFB flag first requires `|consensus.spread_open|≤10`; `CFB Wind` and `NFL Wind`: sustained wind `≥ 15` (temperature only when that league's optional gate is on); `Heat`: home_temp<57 & away_temp<57 & temp>80; `Alt+Heat` (CFB): travel_alt>800 & temp>75. Colors purple/blue/red/saddlebrown; `dot_size = |gs_fg_pct|*4+7` (NOTE: old NFL used fraction → ≈7; new uses percent for both, marked improvement).
- Backtest bucket lookup reproduces the legacy Streamlit `pages/cfb_weather.py` (since removed) first-match semantics against `backtest.json`.

### 7.5 v2 (additive, `model_version='v2'`, shown side by side)
- `w_eff = 0.7*wind_fg + 0.3*gust_fg`; `w_dir = sqrt(cross² + 0.5·head²)` computed from `w_eff` components; `wind_c2 = min(12, 0.55*max(0, w_dir−10)^1.15)`.
- `dir_mult = 0.5` when `wind_dir_fg` ∈ stadium weak set parsed from `weakest_wind_effect` (`'x N'`→all except N; `'E/W'`→{E,W}; `'all'`→∅); else 1.0. `wind_c2 *= dir_mult`.
- `rain_c2 = tier(expected_mm) if precip_prob ≥ 0.4 else 0`, `expected_mm = precip_prob_ens * rain_fg_mm`; no September suppression; zero when roof closed.
- `alt_c2 = min(3.5, 0.0035*max(0, travel_alt−800))`.
- `heat_away2 = heat_c if temp_fg>80 and (home_temp − away_temp) ≥ 12`.
- cold/heat unchanged. `gs_fg_v2 = −(wind_c2+cold_c+heat_c+rain_c2)`; `away_fg_v2 = −max(heat_away2+cold_away, alt_c2)`.
- Coefficients (0.7/0.3, 0.55, 1.15, cap 12, 0.0035, cutoffs) live in `data/calibration.json`, refit weekly by `calibrate.yml` against CLV/closing totals; v1 constants never refit.

## 8. Odds scrapers (`pipeline/odds/`) — per-book contract

All: `class XScraper(BaseScraper)`, `BOOK_NAME`, `async scrape(sport) -> list[GameLine]`, raw capture via `raw_out.capture(book, sport, payload)`, parse via `parsers/<book>.parse(payload, sport) -> list[GameLine]`, env flag `BOOK_<X>_ENABLED` (default 1). Team strings → `odds/teams.normalize_team(sport, raw, book)`; unresolved → `meta.unresolved_names[]` + Degradation(warn) + row dropped.

The odds boundary produces frozen `ScrapeResult` records (`pipeline/scrape_outcomes.py`):
`ok`, `empty`, `upstream_stale`, `fetch_error`, `timeout`, `skipped`, `not_requested`.
Each has book/sport, row count, diagnostic detail, optional stale age, attempted and
shadow-coverage evidence. Scraper `fetch_errors` remain diagnostics; Betcris supplies
an explicit stale marker. Health, volume exemptions and shadow coverage consume the
record. Degradations add `outcome_code` and `empty_book`; the latter identifies the
existing empty-book warning that makes the run status warn. Human reasons and severity
are unchanged. Book-health schema 2 adds `outcome_code` (also exported to meta);
`state.migrate()` maps schema-0/1 diagnostic text once. Partial rows still reset the
empty streak even with a fetch error. A stale upstream feed resets the streak without
claiming recovery. Handoffs optionally preserve typed scrape evidence; old handoffs
remain readable.

| Book | Transport | Endpoint / params | Parse notes |
|---|---|---|---|
| betonline | Playwright chromium + stealth; job B | `offering-by-league {Sport:'football', League: 'nfl'|'nfl-preseason'|'college-football', filterTime:0}` | `GamesDescription[].Game{AwayTeam,HomeTeam,ScheduleText,AwayLine{Spread,Total,MoneyLine},HomeLine{...}}` — key names locked by recon fixture |
| betcris | httpx + public JSON | `/assets/odds/v1/league/{1,2}.json` | Open pregame full-game markets; actual prices and UTC kickoffs; provider observation/TTL freshness at ingest/pricing and actionable deadline; CFB same-URL revalidation. The retired HTML viewer is unsupported. |
| fanduel | httpx | `content-managed-page?page=CUSTOM&customPageId={nfl,ncaaf}&_ak=FhMFpcPWXMeyZxOx`; fallback `competition-page?eventTypeId=1&competitionId=` (12282733 NFL, 11432305 NFL Preseason, 12529073 NCAA Games) | `MONEY_LINE`, `MATCH_HANDICAP_(2-WAY)`, `TOTAL_POINTS_(OVER/UNDER)`; runner `handicap`, `result.type`; event name 'Away @ Home', `openDate` |
| kalshi | httpx | `/events?series_ticker={KXNFLGAME,KXNFLSPREAD,KXNFLTOTAL,KXNCAAFGAME,KXNCAAFSPREAD,KXNCAAFTOTAL}&status=open&with_nested_markets=true&limit=200` | ticker `{SERIES}-{YY}{MON}{DD}{AWAY}{HOME}-{TEAMn|n}`; `floor_strike`; `yes_bid_dollars/yes_ask_dollars`; fee 0.07·P(1−P); main line = strike nearest consensus (else nearest 0.5 prob); ladder → alternates with `is_main=False`; abbr aliases in `aliases/*.json` |
| novig | httpx REST, no browser impersonation | `GET https://api.novig.com/v3/public/catalog/{events,markets}` plus paced `.../markets/{id}/book?depth=1` for NFL/NCAAF moneylines and the spread/total strikes around the two-sided price nearest 50 cents (the public catalog throttles each IP, so the far wings of a ladder are not read). On HTTP 401/403, NBX client-credentials (`NOVIG_CLIENT_ID` + `NOVIG_CLIENT_SECRET` → `POST /nbx/v1/auth/emm-token`, then open markets and `getMarketsByEvent`) | strike is the home handicap; spread outcome text identifies the side; totals use Over/Under; taker price is 1 − best opposing bid; outcomes without an executable taker price are skipped, including NBX last-trade-only prints; no consensus flag, so the pair nearest 50 cents is main; legacy GraphQL captures still replay |
| prophetx | httpx partner API | tournaments filtered by sport 'American Football'/NFL/NCAAF; `get_multiple_markets?market_types=moneyline,spread,total` | `selection.line`, decimal price → American; liquidity |
| pinnacle | httpx guest | `/sports/15/matchups`, `/sports/15/markets/straight?primaryOnly=false` | `type` moneyline/spread/total, period 0; leagues NFL + NCAA; reference weight 3 |
| draftkings (optional) | curl_cffi | eventGroup 88808/87637, category 492 | `displayOdds.american` (U+2212), `points` |

`odds/merge.py`: build `game_key` by matching `(away_id, home_id)` + kickoff within ±36 h to the schedule `Game`; neutral-site flips handled by trying swapped sides; pivot by book; select main line per book/market (`is_main` or nearest consensus); update openers (first-seen per key except the CFB total T−6 baseline described in §7.3, from `openers.json` rehydrated from D1 `openers` if R2 empty); emit `odds_history` deltas (change-only vs `archive_last.json`).

## 9. Scheduling and GitHub Actions

### 9.1 Cloudflare crons (`site/worker/wrangler.toml`)
The current free-plan schedule has exactly two triggers: `"*/30 * * * *"`
(heartbeat and game-day/two-hour refresh dispatch) and `"15 17 * * *"`
(midday full dispatch in season). Only these expressions have `CRON_PLAN`
handlers. Every fire writes the heartbeat first; scheduling uses
`Intl.DateTimeFormat` in `America/New_York` for seasonal and ET trimming.
See `site/worker/SETUP.md` and `docs/notes/refresh-cadence.md` for dispatch details.

Additional dedicated hourly triggers would require Workers Paid, new handlers,
matching `wrangler.toml` entries, and updated tests.

### 9.2 `pipeline.yml`
```
on: workflow_dispatch {sport: nfl|cfb|all (default all), scope: weather|light|full|exchanges (default full), force: bool, safe_refresh: bool}
    schedule: ['17 9,14,20 * * *']    # UTC backstop ≈ old 05:15/10:00/16:20 ET cadence, off-the-minute
concurrency: group football-refresh, cancel-in-progress: false
jobs:
  gate:  ubuntu-latest, 3 min. checkout; setup-python 3.11; pip install httpx; python -m pipeline.gate_check --sport
         outputs: run (skip|scrape), need_playwright (true when scope==full and any book playwright-enabled). fail-open.
  light: needs gate; if run==scrape; timeout 30. checkout; setup-python 3.11 (pip cache); setup-node 20;
         pip install -r requirements.txt (no playwright);
         python scripts/fetch_r2.py state --group pipeline (ordered membership in pipeline/outputs/r2.py);
           missing keys start empty; any other error exits 1 without replacing local state;
         recover recent sent-alert receipts from failed main-branch Actions artifacts before build;
         python -m pipeline.build --sport $sport --scope light --run-id $RUN_ID --no-alerts;
         bounded R2 uploads (8 workers): raw/, snapshots/, content-floor preflight,
           board payloads, state files, meta.json LAST (bounded retries, --remote);
         d1 execute --remote --yes --file=data/d1_inserts.sql if hashFiles;
         python -m pipeline.outputs.r2 --self-check (re-fetch meta, assert run_id, content floor);
         verify published run and notify through pipeline.published_alerts, checkpointing receipts after sends;
         upload-artifact logs. Safe refresh and weather-only scope skip notification.
  playwright: needs [gate, light]; if need_playwright==true; timeout 30. setup-python; pip install playwright playwright-stealth;
         python -m playwright install --with-deps chromium;
         python -m pipeline.build --sport $sport --scope odds --books betonline,betcris --merge-into-r2 --no-alerts
           (fetches board/games_*.json + state, reuses same-workflow weather inputs, re-runs merge/fair/edges);
         publish, archive, self-check and notify in the same order as light;
  notify_failure: needs [gate, light, playwright_scrape, playwright]; if: always() so a skipped Playwright job cannot hide it. One Telegram page when a gate or light failure starts, including a rejected publish, and one page when a later run's main build succeeds. Repeats while the incident is open do not page. The marker is R2 `board/pipeline_health.json`, written only after the send. `FOOTBALL_FAILURE_ALERTS=0` silences it; the pick-alert switch does not. A Playwright/BetOnline failure alone pages only when `TELEGRAM_SYSTEM_ALERTS=1`. Cancelled runs and safe_refresh stay quiet. Other workflows still require `TELEGRAM_SYSTEM_ALERTS=1` and stay on unless `FOOTBALL_FAILURE_ALERTS=0`.
```
The 30-minute per-build backstop accommodates cold weather retrievals. Upload concurrency avoids serial CLI startup overhead. Publication integrity checks and generation readback protect the final marker; quote freshness is decided at pricing rather than by an upload deadline.

All six workflow failure/recovery steps use the stdlib transport in
`scripts/notify_failure.py`; pipeline uses its strict result before storing the
incident marker. State groups, historical membership differences and the shared
backtest/calibration R2 modes are documented in [WORKFLOW_IO.md](WORKFLOW_IO.md).

### 9.3 Other workflows
- `deploy.yml`: on push paths `site/**` → `wrangler d1 migrations apply football-odds --remote` then `cloudflare/wrangler-action@v3` deploy from `site/worker`.
- `ci.yml`: on PR/push → ruff, pytest (with sys.modules stubs), workflow-contract tests, `node --test site/worker/test`.
- `build-stadiums.yml`: workflow_dispatch → `python -m pipeline.stadiums.build_stadiums` → opens PR (peter-evans/create-pull-request) with diff; never commits to main.
- `backtest.yml`: schedules `'17 13 * * 0'` (Sun 09:17 EDT / 08:17 EST, CFB after Saturday) and `'17 13 * * 2'` (Tue 09:17 EDT / 08:17 EST, NFL after Monday night) + dispatch → `python -m pipeline.backtest` → R2 `board/backtest.json` + `data/backtest/*.parquet`; each scheduled run sends the matching league's post-mortem via `pipeline.alerts --digest postmortem --sport …`.
- `calibrate.yml`: schedule weekly Tue after backtest → `python -m pipeline.calibrate` → PR updating `data/calibration.json`.
- Season gating: `gate_check.py` skips when no kickoff within `HORIZON_DAYS` = 45 days for the requested sport (CFB dark Jan–Jul after bowls; NFL skip Mar–Jul); `--force` bypasses.
- Two horizons in `pipeline/build.py`: the **weather window** `[now−6h, now+10d]` (`WINDOW_AFTER_D`) bounds forecasts, impact, cards, legacy files and alerts; the **odds horizon** `[now−6h, now+45d]` (`ODDS_WINDOW_AFTER_D` == `gate_check.HORIZON_DAYS`, pinned by test) bounds which schedule games scraped lines are matched against, so openers, `history.json` series, `archive_last` and D1 `odds_history` / `openers` / `games` rows (impact columns NULL until the game has a card) start when a book first posts the line.

## 10. Notification policy and receipts

Telegram delivery is retired by default behind `FOOTBALL_TELEGRAM_ENABLED`;
only `1` restores it. `pipeline/alerts.py` orchestrates the single policy in
`pipeline/alert_policy.py`, called by the build and post-publication sender.
The owner-review outbox also reuses policy collection/planning without transport
or delivery receipts. See `TELEGRAM_RETIREMENT.md` and `owner-review-outbox.md`.

Signal eligibility is weather-based (Low or higher by default), with
`TELEGRAM_MIN_TIER` and `TELEGRAM_MAX_LEAD_DAYS` (default 7) controlling eligibility.
Missing prices, missing fair totals and negative edges remain informational.
Games require a valid future kickoff and stop notifying at kickoff. A first
notice keeps the stable identity
`edge|{season}|{week}|{game_id}|total|under|best|{model_version}`;
existing book/model-keyed markers still dedupe the same play.

Routine messages target 08:00 and 17:00 America/New_York with a five-minute
recovery window. At most two successful routine messages per default chat and
local day combine NFL/CFB first notices and reminders. High/Very High first
notices and first notices whose kickoff precedes the next routine slot may send
immediately, using sport-specific chats with the default chat as fallback.
Routine summaries prioritize unsent first notices and fit one bounded message.
Every pass rebuilds waiting candidates from current cards. Legacy stored queue
keys still load, but are ignored and cleared during enabled planning; snapshots
have no delivery or replay path. There is no legacy quiet-hour budget engine.

Only explicit user bet confirmations suppress weather reminders and permit a
one-time CLEAR notice. CLEAR requires fresh, positive invalidation evidence;
missing/degraded inputs do not establish invalidation. Confirmation state is
checked again before delivery. Line/price/forecast follow-up alerts, opener
digests and automatic open-signal snapshots have been removed.

Transport remains `utils/telegram.py` (HTML). Mark only after successful send:
`alerts.json` sent markers (cap 500), records and feed are preserved, mirrored
to D1 and `alerts_feed.json`, and recoverable from D1. Unsent `first_signals`
retain the first observed qualifying quote across retries and routine waits.
Frozen `first_sent_at` / `first_line` / `first_odds` remain the delivered entry
used for grading; an unpriced first notice does not gain a retrospective bet.
CLV settlement and historical records remain compatible.

Book-health down/recovery paging remains independent of system-alert opt-in.
Run-level failure/recovery paging remains in `pipeline/failure_page.py` behind
`FOOTBALL_FAILURE_ALERTS`, with Playwright-only failures additionally requiring
`TELEGRAM_SYSTEM_ALERTS=1`. The removed in-run OPS candidate router is separate
from these retained failure pages.

Worker heartbeat paging also runs inside the existing `pipeline.failure_page
plan` entry point in `notify_failure`, after every workflow outcome, including
skipped builds. This covers the sparse GitHub `schedule:` backstop even when
the Worker is silent; it needs no workflow change or new stored object. The
independent `heartbeat` incident and last observation live inside the existing
`board/pipeline_health.json`. A tick strictly older than
`HEARTBEAT_STALE_HOURS=20` (`pipeline/model/config.py`) pages once; exactly 20
hours is fresh. A fresh advancing tick sends one recovery. A missing, invalid
or future clock is unknown until persisted unknown observations span more than
20 hours with no observed usable tick. This establishes absence as far as
existing observations show, not continuous monitoring between runs. An R2 read
error breaks that observation window; unknown never clears an open incident.
Observation clocks may be saved without sending, but the incident's `open`
receipt changes only in the existing post-delivery `commit` step. Failed sends
retry on the next run, including recoveries. Pipeline and heartbeat incidents
can share one delivered message without clearing each other's receipts.

`FOOTBALL_FAILURE_ALERTS=0`, safe refresh (`TELEGRAM_DISABLED=1`), explicit
`SAFE_REFRESH`, and cancellation leave both incidents untouched. Neither
`FOOTBALL_TELEGRAM_ENABLED=0` nor `TELEGRAM_SYSTEM_ALERTS=0` silences heartbeat
pages. `pipeline/heartbeat.py` supplies the shared Python verdict published as
`meta.heartbeat_health` and in `status.json`; `/api/status` forwards the newest
Python observation from that meta or the existing failure marker, so a skipped
build does not hide a stale verdict. Status
shows its evaluation time, uses no JavaScript heartbeat threshold and falls
back to neutral unknown for older publications. This is a publication-time
observation, not a continuously updated uptime monitor.

Worker cron failure or heartbeat-write failure is detectable if GitHub's
backstop still runs and can read state and send Telegram. Detection occurs at
the first successful check after the threshold, not necessarily at hour 20.
A live heartbeat with broken dispatch is outside this check (run failure and
refresh diagnostics remain separate). Disabled GitHub Actions, both schedulers
stopping, an unavailable checker or failed notification transport cannot be
detected reliably from inside the pipeline; those need an independent external
uptime check. The Worker normally writes every 30 minutes year-round, so a
2-hour threshold would be a reasonable future tuning; code retains 20 hours.

The sole alert CLI digest is `--digest postmortem --email-fallback`, invoked by
`backtest.yml` (CFB Sunday, NFL Tuesday), with sport/state/backtest file arguments.
It renders results, same-book close/CLV and forecast-versus-actual weather; SMTP
can send the complete report if Telegram fails or truncates. `--dry-run` renders
without transport or persistence. Retirement exits before SMTP fallback.

## 11. Frontend spec (`site/web/`)

### Execution preview

Telegram now enriches qualifying pregame cards with public depth immediately before
collecting alerts, using `pipeline/alert_liquidity.py` and the Node bridge
`scripts/alert_liquidity.mjs`. It shares the admin preview's Kalshi/Polymarket US
market validation and fee math; existing pipeline jobs already install Node.
Only the main under totals in the fresh price comparison are included. Live top
prices and sizes replace the corresponding alert quotes together. Known empty
books cannot become the best quote; unknown sizes are explicitly unverified.
The ladder walks verified price levels by the existing estimated ROI (each total
retains its own win probability), up to a $500 fee-inclusive budget, showing
available shares/dollars and the portion used at each level. Whole-share rounding
or insufficient depth leaves an explicit unallocated amount. Novig/ProphetX depth
is not connected and contributes no assumed funds. Requests are read-only and
bounded; missing Node/API failures preserve weather alerts with size unverified.
Snapshots older than 60 seconds at enrichment are rejected, and displayed depth
is timestamped. Long signal messages and open-signal snapshots paginate without
dropping ladder levels. A partial send is not marked as a completed alert.

The admin-only Execution tab includes a sport/game selector and a read-only,
on-demand under-total depth preview. Its API also requires admin authentication.
The game list includes upcoming games independently of table filters. The
budget ($1–$10,000) includes taker fees; the user chooses an exact half-point
total and a maximum all-in cost per $1 payout. No orders, account connections,
fund transfers, or balance queries are implemented. This is a public liquidity
simulation, not a trade authorization or a reserved quote.

`GameCard.execution_markets` retains canonical Kalshi, Polymarket US and Novig market
identifiers for main and alternate half-point totals. The Worker resolves IDs
from the current server-side card, never client-supplied market IDs. It fetches
live metadata, fee parameters and full depth using GET only, rejects closed or
unverified contracts, and converts over/YES bids into under/NO asks. A failed
venue is reported separately. Novig's typed event, market and opposing outcome
IDs, kickoff, live fee schedule and native one-cent payout are validated.
ProphetX and 4CX remain unavailable until their depth/account integration is verified.

The router ranks actual size-specific rounded taker debits and enforces price
ceilings using integer microdollars. Kalshi uses six-decimal fee and four-decimal
direct-member debit; Polymarket US rounds fees to cents half-even; Novig rounds
fees to five decimals half-up and contracts pay one cent. Rates come from live
venue metadata. Unknown fee models fail closed; deferred rebates are excluded.
Legacy `budget` is fee-inclusive. `stake` targets cash principal separately from
fees, with a possible whole-contract overshoot reported exactly. One exact total
and verified actual settlement group is selected; distinct venue void and
postponement policies are never pooled into a stake promise. Snapshots expire
15 seconds after acquisition begins, with a 25-second route-owned response
deadline even if a provider ignores cancellation. These previews do not verify
account balances or eligibility and never authorize an order.

References: [Kalshi order book](https://docs.kalshi.com/api-reference/market/get-market-orderbook),
[Kalshi fee rounding](https://docs.kalshi.com/getting_started/fee_rounding),
[Polymarket US depth](https://docs.polymarket.us/api-reference/markets/get-market-book),
[Polymarket US fees](https://docs.polymarket.us/fees).

Before enabling execution, add authenticated adapters and balance/eligibility
checks, reconcile order and fill state durably (including ambiguous timeouts),
validate venue contract units and settlement differences, and test in sandbox.
Any first live order or account funding requires the user's specific approval.
Novig's `clientId` is not an idempotency key; a blind retry creates another order.

### Existing board views

Vanilla JS, no build step. Copy golf `index.html` CSS shell + `app.js` scaffolding (fetch `data/*.json?bust`, `auth/me`, meta polling → reload, table sort/filter, hover cards). Vendored MapLibre GL JS/CSS + uPlot. Basemap: OpenFreeMap style URL (no key); fallback option Protomaps PMTiles in R2 range-served by Worker.

Views (tabs, URL hash state `#sport=nfl&week=3&view=map&game=...&signal=...&book=...&minEdge=...`): **NFL Map**, **CFB Map**, **Signals** (preset filters replacing combined_signals.py), **Table**, **Alerts**, **Backtest**, **Status**.

Header: sport/week selectors; 'Updated HH:MM ET (viewer tz) · next run ~HH:MM'; book-status chips green/amber/red from `meta.books`; degradation banner(s).

Map markers (SVG symbol layer): fill by impact tier (palette green No, blue Low(Wind), black Low(Rain), red Low(Temp), orange Mid, purple High, darkred Very High; Signals view purple CFB Wind/blue NFL Wind/red Heat/saddlebrown Alt+Heat); ring color = rain (black) / heat (red) driver; radius = old buckets 7/15/25/40/50 by tier, or by |edge_pts| of best edge in Edge mode; opacity = confidence (0.4..1.0) with toggle to static wind_vol; wind arrow rotated to `wind_dir_deg` with length ∝ wind_fg; thin field-axis line rotated to `orient_deg`; hollow marker for dome/closed roof; clustering below zoom 4; toggles show domes / show watch tier. Hover card = old template (Game, Wind, Gust, Temp, Rain mm + prob, Impact %, Total open/now, Spread open/now, Location, Volatility, Best edge, Record/ROI where backtest matched).

Detail drawer (click / deep link): hourly weather strip kickoff−1h..+4h with ensemble P10–P90 band; forecast-drift sparkline (wx_history); stadium card with compass (orientation, weakest wind set, roof, elevation, year built); three old tables (Weather / Odds per book open→now with fair column and edge chips / Game Info); line-history uPlot per book with fair overlay + alert markers; per-game alerts timeline with CLV.

Table view: all GameCard columns, sortable, filters (sport, week, signal, min edge, book, kickoff window, domes); default view under 700 px. Alerts tab: `alerts_feed.json` with filters and CLV. Backtest tab: weekly post-mortem (default), season/week rollups, bucket grid, stadium results, and matched games. Status tab: last 20 runs, stage timings, counts vs baseline, degradations, unresolved names.

## 12. Worker routes (`site/worker/index.js`)
- Basic Auth gate (any user + `BOARD_PASSWORD`; admin `BOARD_ADMIN_USERNAME`/`BOARD_ADMIN_PASSWORD`), realm 'football-board'.
- `GET /` → `/index.html` after auth; other paths → `env.ASSETS.fetch`.
- `GET /data/<name>.json` → R2 `board/<name>` (sanitized `[a-zA-Z0-9._-]`, `.json` required), `no-store`.
- `GET /api/history?game_id&market&book` → D1 odds_history (≤2000 rows).
- `GET /api/wx?game_id` → weather_history.
- `GET /api/alerts?sport&season&week` → alerts.
- `GET /api/runs?limit=20` → runs.
- `POST /refresh {sport, scope}` (admin) → `dispatchBoard` unless `boardRunActive`.
- `GET /auth/me` → `{role}`.
- `scheduled()` per §9.1. Bindings: `ODDS` R2 `football-board`, `DB` D1 `football-odds`, `ASSETS`.

## 13. Robustness contracts (tests pin these)
- R2 state fetch: NoSuchKey → empty default with `schema_version`; any other error → `exit 1`.
- State JSON `migrate()` from any older `schema_version`; unknown newer version → fail.
- `allow_nan=False` on every served JSON; probabilities clamped to finite (0,1).
- meta.json pushed last; self-check after publish; content floor 50% of each sport this run rebuilt, and an empty rebuild is rejected, unless `--force`.
- Per-row identity checks: every GameLine `game_id` must exist in this run's schedule; kickoff drift >36 h → drop + Degradation.
- Openers are first-seen and immutable except CFB totals, which are rebased to kickoff−6 days from change-only history and upserted; D1 `openers` is used to rehydrate.
- `git commit` (Phases 1–2) happens before R2 push.
- All PAT curls: `-fsS --max-time 30`, capture status, `::error` on 401/403.
- Workflow Telegram failure steps outside the pipeline require explicit `TELEGRAM_SYSTEM_ALERTS=1`. The pipeline pages, without that switch, when a publish is rejected or the gate or light job fails. A Playwright-only failure still requires the switch. The pipeline owns one run-level notification after all jobs. Concurrency group `football-refresh` remains on pipeline/backtest/calibrate/build-stadiums.

## 14. Secrets
GitHub repo secrets: `CLOUDFLARE_API_TOKEN` (Workers Scripts:Edit, R2:Edit, D1:Edit), `CF_ACCOUNT_ID` (= ba4875f01f2bc46dd48e1e26d2ec9080, exported as `CLOUDFLARE_ACCOUNT_ID`), `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` (+ optional `TELEGRAM_CHAT_ID_NFL`, `TELEGRAM_CHAT_ID_CFB`), optional weekly-report SMTP (`POSTMORTEM_EMAIL_TO`, `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM`, `SMTP_USE_SSL`, `SMTP_STARTTLS`), `CFBD_API_KEY`, `PROPHETX_API_KEY` or `PROPHETX_ACCESS_KEY`+`PROPHETX_SECRET_KEY`, optional `R2_ACCESS_KEY_ID`/`R2_SECRET_ACCESS_KEY` (boto3 path), optional `NOVIG_CLIENT_ID`/`NOVIG_CLIENT_SECRET` (NBX fallback, passed into the pipeline light job; the public catalog does not use them). Optional variable `TELEGRAM_SYSTEM_ALERTS=1` enables aggregated operations paging; default is `0`. Derived env: `PROPHETX_ENABLED`, `BOOK_*_ENABLED`.
Worker secrets (`wrangler secret put`): `BOARD_PASSWORD`, `BOARD_ADMIN_USERNAME`, `BOARD_ADMIN_PASSWORD`, `GH_DISPATCH_TOKEN` (fine-grained PAT, Actions:write on football_weather; expiry tracked), `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`.
Local dev: `.env` (python-dotenv), never committed.

## 15. Risks (carried from design + judges)
Model reverse-engineering boundary ambiguities (rain 5.1–6.6 mm, heat-away cutoff 62–67, alt 900/1000, alt-vs-heat override); anti-bot from Actions IPs (BetOnline CF, FanDuel Akamai) → Playwright fallback, low cadence, dark-book alerts, Odds API gap-fill; ToS (Kalshi/FanDuel/Novig deprecation) → private site, no republishing; team-name canonicalization across 6+ books for ~135 FBS + FCS → alias tables + rapidfuzz + unresolved alerts; CF free cron budget/10 ms CPU → Workers Paid; weather semantic shifts (mm vs in, curated vs computed vol/orientation) → keep `*_static` columns and validate via backtest before promoting v2; Open-Meteo non-commercial tier, NBM no gusts, HRRR 18 h, NWS 7 d → stitching with source/lead stamps + confidence gate; Edge semantics now market-relative → documented in UI; state integrity → R2 fetch fails job on transient error, D1 second source; stadium build deps (shapely, timezonefinder, Overpass limits) → preseason enrichment PR workflow with curated precedence; pip installs need user approval per CLAUDE.md.

### Total price comparison

Published cards are immutable pricing snapshots. Python selects usable lines at one pricing clock, retaining the one-hour age ceiling, provider expiry, actionable deadlines and REFERENCE_BOOKS exclusion. That clock is published as `fair.priced_at` (ISO UTC); it remains intact when an unrebuilt league is retained under a new run ID. Original quote observations, `source_updated_at`, `updated_at`, provider `expires_at`, `actionable_until` and `last_observed` remain plain data. Synthetic scrape-plus-one-hour expiry remains for action-time consumers. Historical openers and captured line history remain intact.

BetCris is always reference, not an entry: Python excludes it from consensus, fair, edges, n_books and the spread average. Its scraper still validates league identity, observation clocks and sport-specific ingest ceilings, including CFB same-URL revalidation. Download and catalog clocks never renew observations.

Serialization, upload, Worker reads and browser renders never expire quotes or recalculate derived values. Publication retains content-floor checks, ordered phases, normal retries, generation hashing/readback verification and meta-last pinning. There is no quote look-ahead reserve or freshness deadline on the commit marker.

The browser shows quote age as "observed N min ago" in existing hovers/details. Derived consensus/fair/edge displays keep their numbers; after 150 minutes they gain a muted stale style and "priced N min ago" in the existing status/hover. The single presentation threshold is in table.js. The 15-second render timer continues updating ages, scheduler health and stake-check lifecycle. Scheduler refresh health and retained-league warnings are separate from quote age.

Execution previews, fresh-odds, exchange refresh, resident quote overlays, alert liquidity enrichment and alert policy freshness gates still require their original live clocks and expiry checks; a saved board never authorizes action.

Final merged temperature, wind and rainfall are checked independently of signal
eligibility and point handoff. Missing values remain null and emit current
warnings; recovered fields do not inherit an obsolete failure warning. The
drawer lists missing fields. Existing signal/model thresholds remain unchanged.

Health treats warning degradations, thin books and a missed expected refresh
(90-minute grace) as degraded. During 7 AM–11 PM ET in season, a league board
older than 3 hours is a separate warning (`refresh.leagues`), including when
the other league was just rebuilt. In season, `next_run_eta` is the sooner of the
next game-day Worker hour and the next odd ET hour from 7 AM through 11 PM.
The GitHub backstop is not advertised. No cron triggers were added: both
cadences ride the existing two Worker crons. Odd ET hours dispatch both
leagues in season even inside a single-sport game window. `/api/status` and
`meta.refresh` report `ok`, `overdue`, or `missed`, plus per-league age.
The Worker owns `cf_heartbeat.json` and `cf_dispatch.json`; builds never upload
old heartbeat ticks. Dispatch receipts survive heartbeat-only ticks and record
missing token, rejected dispatch or GitHub acceptance. Acceptance does not prove
workflow completion. Historical trigger failures without receipts remain unknown.

The Best under column ranks fresh main-line unders by estimated ROI per dollar at risk; the drawer compares both sides. ROI = P(win) / cost + P(push) - 1, with cost from executable American odds including quoted vig and known exchange taker fees. Fair cost = P(win) / (1 - P(push)). Execution cost is not devigged. Integer sportsbook totals refund the stake; half points have no push. A discrete logistic score CDF is anchored on the active model fair total and consensus probability, with local slope from PTS_PROB_TOTAL. Push mass is the difference between adjacent half-point CDF values. This is an explicitly labeled estimate, not calibrated football key-number frequencies. Quotes older than one hour and games already started are not ranked. Thin consensus has no comparison. All-negative comparisons retain a negative EV label. Slippage and size-specific fee rounding are excluded. Existing fair/edge and alert selection rules are unchanged.

Polymarket US uses the public gateway.polymarket.us /v2/leagues/{nfl,cfb}/events endpoint with bounded pagination and raw capture before parsing. When that list omits full-game spreads and totals, each listed game is completed from /v1/events/slug/{slug} before parsing. Only full-game total, spread and winner market types are accepted. Long execution uses bestAskQuote, opposite execution uses 1-bestBidQuote. feeCoefficient * p * (1-p) is added before converting to American odds; midpoint probabilities remain separate for consensus. Integer exchange strikes are excluded until their settlement semantics are supported. BOOK_POLYMARKET_US_ENABLED controls the feed.

PLAY and UPDATE alerts show best overall and best exchange total prices for the alerted side, using the same fresh-quote estimated ROI ranking. Exchange eligibility is NoVig, Kalshi, ProphetX and Polymarket US. Stadium wind history comes from the latest read-only `board/backtest.json`: unique graded games at that stadium in the same sport, selected by the existing NFL Wind / CFB Wind combined-signal rules using closing forecasts and opening spreads. Results are under W-L-P versus closing totals, with sample size, seasons and source date; missing history is explicitly unavailable. Unrelated all-weather stadium aggregates are not substituted.

Dashboard kickoff, hourly-weather and update timestamps display in `America/New_York` (EST/EDT automatically). GameCard date/time labels are also Eastern. UTC instants and venue-local `kickoff_local` / `tz` remain unchanged for weather selection and calculations.
