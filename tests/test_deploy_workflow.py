"""Contract tests for .github/workflows/deploy.yml + site/worker/wrangler.toml
(PLAN Phase 3): migrations run before deploy, Worker tests gate the deploy,
manual dispatch, paused Worker triggers and bindings."""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / ".github" / "workflows" / "deploy.yml"
WRANGLER = ROOT / "site" / "worker" / "wrangler.toml"


@pytest.fixture(scope="module")
def text() -> str:
    return DEPLOY.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def wf(text: str) -> dict:
    return yaml.safe_load(text)


@pytest.fixture(scope="module")
def toml_text() -> str:
    return WRANGLER.read_text(encoding="utf-8")


def _steps(wf: dict) -> list[dict]:
    return wf["jobs"]["deploy"]["steps"]


def test_deploy_is_manual(wf: dict):
    assert set(wf[True]) == {"workflow_dispatch"}


def test_concurrency_queues(wf: dict):
    assert wf["concurrency"]["group"] == "football-deploy"
    assert wf["concurrency"]["cancel-in-progress"] is False


def test_migrations_apply_remote_before_deploy(wf: dict):
    names = [s.get("name", s.get("uses", "")) for s in _steps(wf)]
    i_test = next(i for i, n in enumerate(names) if "unit tests" in n)
    i_mig = next(i for i, n in enumerate(names) if "migrations" in n)
    i_dep = next(i for i, n in enumerate(names) if "Deploy" in n)
    assert i_test < i_mig < i_dep
    mig = _steps(wf)[i_mig]
    assert "d1 migrations apply football-odds --remote" in mig["run"]
    assert mig["working-directory"] == "site/worker"


def test_deploy_uses_wrangler_action(wf: dict):
    dep = next(s for s in _steps(wf) if "wrangler-action" in s.get("uses", ""))
    assert dep["with"]["workingDirectory"] == "site/worker"
    assert dep["with"]["command"] == "deploy"
    assert dep["with"]["wranglerVersion"] == "4"


def test_ci_bundles_with_the_deployment_major_without_upload():
    ci = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    assert set(ci[True]) == {"workflow_dispatch"}
    bundle = next(s for s in ci["jobs"]["test"]["steps"] if s.get("name") == "Worker bundle check")
    assert bundle["working-directory"] == "site/worker"
    assert "wrangler@4 deploy --dry-run" in bundle["run"]
    assert "CLOUDFLARE_API_TOKEN" not in str(bundle)


def test_no_continue_on_error(text: str):
    assert "continue-on-error" not in text


def test_telegram_only_on_failure(wf: dict):
    tg = next(s for s in _steps(wf) if "Telegram" in s.get("name", ""))
    assert tg["if"] == "${{ failure() && vars.TELEGRAM_SYSTEM_ALERTS == '1' && (vars.FOOTBALL_FAILURE_ALERTS || '1') != '0' }}"


# ---- wrangler.toml ------------------------------------------------------------------

def test_wrangler_bindings(toml_text: str):
    assert 'name = "football-board"' in toml_text
    assert 'main = "index.js"' in toml_text
    assert 'directory = "../web"' in toml_text
    assert 'run_worker_first = ["/*"]' in toml_text
    assert 'html_handling = "none"' in toml_text
    assert 'binding = "ODDS"' in toml_text and 'bucket_name = "football-board"' in toml_text
    assert 'binding = "DB"' in toml_text and 'database_name = "football-odds"' in toml_text
    assert 'migrations_dir = "migrations"' in toml_text


def test_wrangler_collection_is_paused(toml_text: str):
    assert re.search(r"^\[triggers\]\s*\ncrons = \[\]$", toml_text, re.MULTILINE)
    assert 'FOOTBALL_COLLECTION_PAUSED = "1"' in toml_text


def test_migrations_exist_in_order():
    mig_dir = ROOT / "site" / "worker" / "migrations"
    names = sorted(p.name for p in mig_dir.glob("*.sql"))
    assert names[:3] == ["0001_init.sql", "0002_alerts.sql", "0003_runs.sql"]
    sql = "\n".join(p.read_text(encoding="utf-8") for p in mig_dir.glob("*.sql"))
    for table in ("stadiums", "teams", "games", "weather_history", "odds_history", "openers", "alerts", "runs"):
        assert re.search(rf"CREATE TABLE(?: IF NOT EXISTS)? {table}\b", sql), table
