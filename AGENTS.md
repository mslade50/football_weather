# AGENTS.md — football_weather

Global rules come from `mslade50/agent-rules`, installed on this machine as `~/.claude/CLAUDE.md` and `~/.codex/AGENTS.md`. This file holds football_weather facts only.

## Deploy and live board
- Automatic collection is paused. The Worker has zero cron triggers and the pipeline, backtest, calibration, CI and deploy workflows require manual dispatch.
- For a Worker-only deploy, run local tests and then `npx wrangler deploy` from `site/worker`. The manual GitHub deploy workflow also applies remote D1 migrations and is reserved for separately authorized data changes.
- After deploying, load the live board (Worker `football-board`; `/api/status`, Status tab) to confirm the change.
- To refresh board data and activate a data or model change, dispatch the `pipeline` workflow (`.github/workflows/pipeline.yml`, `gh workflow run pipeline.yml`), then confirm `board/meta.json` `run_id` matches the new run.

## Outputs
- Builds publish board JSON, raw captures, snapshots and state to R2, plus D1 SQL.
- The retired Streamlit file exports are removed. Preserve published fair values
  and the separate backtest grid workbook fixture.

## Review
Delivery is direct push to main per the owner's global rules.
Checks are `python -m pytest tests -q` and `node --test site/worker/test/*.test.mjs`, chosen to fit the change.

## Notification engine

`pipeline/alert_policy.py` is the single policy for first notices, routine reminders
and explicitly confirmed-bet CLEAR notices. `pipeline/alerts.py` retains formatting,
delivery receipts/feed, book-health paging and the postmortem CLI/email fallback.
Telegram delivery defaults off behind `FOOTBALL_TELEGRAM_ENABLED`. Legacy stored
queue keys remain loadable but are never replayed. See `docs/ARCHITECTURE.md` §10.

## Pricing snapshots

Python selects usable quotes once at pricing. Published cards preserve original quote clocks
and `fair.priced_at`; serialization, upload, Worker reads and browser rendering do not
expire or reprice them. Browser ages and the 150-minute stale style are presentational.
Execution, resident, exchange refresh and alert freshness gates remain independent.
