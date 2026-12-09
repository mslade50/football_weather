# AGENTS.md — football_weather

Global rules come from `mslade50/agent-rules`, installed on this machine as `~/.claude/CLAUDE.md` and `~/.codex/AGENTS.md`. This file holds football_weather facts only.

NFL + college-football weather/odds board: schedule → stadiums → weather →
impact model → odds scrapers → fair/edges → JSON board (Cloudflare Worker + R2 +
D1) + alerts. Design docs: `docs/AUDIT.md`, `docs/ARCHITECTURE.md`,
`docs/PLAN.md` (phased build; read the phase you are working on first).
Reference implementation for scrapers/board/workflows: `../golf_scraping`.

Signal decisions are published once in GameCard.process by pipeline/model/process.py.
The UI renders that record without threshold fallbacks; stored-snapshot alert
compatibility uses process.decision_for. See docs/PROCESS_SPEC.md.

Scrape outcomes use `pipeline/scrape_outcomes.py`; schedule status codes and
pre-kickoff eligibility use `utils/game_status.py`. Preserve raw card `status`;
new cards also publish `status_code`. See docs/BOUNDARY_TYPES.md.
Finite coercion lives in `utils/numbers.py`; nullable UTC parsing lives in
`utils/timeutil.parse_iso_utc`. Specialized legacy/provider policies stay explicit.

## Deploy and live board
- Automatic collection is paused. The Worker has zero cron triggers and the pipeline, backtest, calibration, CI and deploy workflows require manual dispatch.
- For a Worker-only deploy, run local tests and then `npx wrangler deploy` from `site/worker`. The manual GitHub deploy workflow also applies remote D1 migrations and is reserved for separately authorized data changes.
- After deploying, load the live board (Worker `football-board`; `/api/status`, Status tab) to confirm the change.
- To refresh board data and activate a data or model change, dispatch the `pipeline` workflow (`.github/workflows/pipeline.yml`, `gh workflow run pipeline.yml`), then confirm `board/meta.json` `run_id` matches the new run.

## Outputs
- Builds publish board JSON, raw captures, snapshots and state to R2, plus D1 SQL.
- The retired Streamlit file exports are removed. Preserve published fair values
  and the separate backtest grid workbook fixture.

## Environment
- Native Windows, Git Bash. `python` (3.10) not `python3`. No 3.11-only syntax
  (no `except*`, `StrEnum`, `tomllib`).
- Contracts use stdlib dataclasses; fuzzy matching uses `difflib` behind a
  try-import of `rapidfuzz`.
- Tracked reference data: human-owned `data/stadiums.csv`, builder-owned
  `data/stadiums_enriched.csv`, `data/climatology.csv`, `data/teams.csv`,
  `data/aliases/`, `data/raw/` and `tests/fixtures/`. Other generated data is not
  committed. Board JSON,
  raw captures and snapshots are published to R2; SQL is archived to D1.
  `pipeline.yml` has no `git commit` step (pinned by test).
- Secrets only via env / `.env` (python-dotenv) / GitHub + Worker secrets.

## Rules
- **`sport` is threaded through every function that touches games** (`nfl` |
  `cfb`). No module-level league constants.
- **Raw-first**: every external fetch is captured verbatim (`raw_out`) before
  parsing; parsers are pure (`parsers/<book>.parse(payload, sport)`) and are
  tested from scrubbed fixtures under `tests/fixtures/raw/`.
- Canonical keys (ARCH §4.1): `game_id = f"{sport}:{season}:{week}:{away}@{home}"`,
  odds key `game_id|market|side|book`, markets `ml|spread|total`, sides
  `home|away|over|under`.
- v1 impact model (`pipeline/model/impact.py`) is frozen: reproduces the legacy
  numbers exactly and is pinned by `tests/test_impact_v1.py`. Improvements go
  in v2 side by side; alerts stay on v1 until the Phase 6 promotion gate.
- The board is `site/web/` (Table, NFL/CFB maps, Alerts, Status tabs) served
  by the Worker. Preserve published JSON keys, including `fair.my_total`,
  `fair.my_spread`, `fair.edge_legacy` and `fair.edge_s_legacy`.
- State files (`pipeline/state.py`) carry `schema_version`; load through
  `migrate()`; openers are never overwritten; alert markers are recorded only
  after a successful send.
- Served JSON uses `allow_nan=False`; meta.json is pushed last.

## Review
Delivery is direct push to main per the owner's global rules.
Checks are `python -m pytest tests -q` and `node --test site/worker/test/*.test.mjs`, chosen to fit the change.

## Tests
- `python -m pytest tests -q` from the repo root; `pyproject.toml` sets
  `pythonpath = ["."]`.
- Stub heavy/optional deps at the top of a test with
  `sys.modules.setdefault("playwright", MagicMock())` (see
  `golf_scraping/tests/test_betcris.py`); never require network.
- Workflow YAML changes must update the workflow-contract tests
  (`tests/test_pipeline_workflow.py` etc.) that pin string invariants.
- Lint: `ruff check .`.

## Layout (abridged; full tree in ARCH §3)
```
pipeline/   build.py contracts.py state.py gate_check.py run_context.py alerts.py
            schedule/ stadiums/ weather/ model/ odds/ outputs/
utils/      telegram.py timeutil.py
scripts/    recon_book.py _git_history.py
site/       worker/ (wrangler.toml index.js migrations/ SETUP.md test/)
            web/ (index.html app.js table.js map.js drawer.js alerts.js status.js vendor/)
tests/      fixtures/ (raw/ legacy/ golden parquet)  test_*.py   (`node --test site/worker/test/*.test.mjs` for the Worker)
main.py     on-demand scraper CLI: --book --sport --market --output --headed
```

## Notification engine

`pipeline/alert_policy.py` is the single policy for first notices, routine reminders
and explicitly confirmed-bet CLEAR notices. `pipeline/alerts.py` retains formatting,
delivery receipts/feed, book-health paging and the postmortem CLI/email fallback.
Telegram delivery defaults off behind `FOOTBALL_TELEGRAM_ENABLED`. Legacy stored
queue keys remain loadable but are never replayed. See `docs/ARCHITECTURE.md` §10.

`pipeline/failure_page.py` also checks the Worker heartbeat on every workflow
outcome (including skipped builds and GitHub backstop runs). Its independent
incident uses the existing `pipeline_health.json`; `FOOTBALL_FAILURE_ALERTS=0`,
safe refresh, cancellation and `TELEGRAM_DISABLED=1` silence ops pages.
`meta.heartbeat_health` is the Python verdict used by Status, with a 20-hour
threshold in `pipeline/model/config.py`; pick-alert retirement does not gate it.

## Pricing snapshots

Weather source failures retain a complete prior point from existing `wx_last.json`
state for at most 12 hours (`WEATHER_RETENTION_MAX_AGE_H`). Retained cards keep
original clocks, show their age, and are display-only: aged/unknown decisions,
no alerts or CLEAR, and no new weather-history/obslog observation. Old v1 state
cannot retain a point until a complete v2 snapshot has been saved.

Python selects usable quotes once at pricing. Published cards preserve original quote clocks
and `fair.priced_at`; serialization, upload, Worker reads and browser rendering do not
expire or reprice them. Browser ages and the 150-minute stale style are presentational.
Execution, resident, exchange refresh and alert freshness gates remain independent.
