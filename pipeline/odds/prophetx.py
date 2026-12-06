"""ProphetX football lines via the partner Market Data API.

Transport adapted from ``golf_scraping/scrapers/prophetx.py`` (auth, route
prefixes, tournament -> events -> markets walk); parsing lives in
``pipeline/odds/parsers/prophetx.py``.

Credential options (issued by ProphetX), read from the environment (the repo
``.env`` is loaded if python-dotenv is installed):

* ``PROPHETX_ACCESS_KEY`` + ``PROPHETX_SECRET_KEY`` -- exchanged at
  ``POST /auth/login`` for a Bearer session; uses the Trading API's read-only
  ``/mm/get_*`` endpoints.
* ``PROPHETX_API_KEY`` -- affiliate/read-only key sent directly in the
  ``Authorization`` header; uses the ``/affiliate`` Market Data API.

``PROPHETX_API_BASE_URL`` overrides the production base (a sandbox URL must
never be used on the live board).  ``BOOK_PROPHETX_ENABLED=0`` disables the
book.  The ``market_types`` filter on ``get_multiple_markets`` is sent but the
API still returns derivative markets, so the parser filters by market id.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any

import httpx

from bookfeeds_core.prophetx import DEFAULT_BASE_URL, ProphetXClient
from bookfeeds_core.prophetx import ProphetXConfigError as ProphetXConfigError
from pipeline.contracts import GameLine
from pipeline.odds.base import BaseScraper, Capture
from pipeline.odds.base import load_dotenv_once as _load_dotenv
from pipeline.odds.parsers import prophetx as parser

logger = logging.getLogger(__name__)

API_VERSION = "v3"
MARKET_TYPES = "moneyline,spread,total"
CHUNK = 100


def enabled() -> bool:
    return os.environ.get("BOOK_PROPHETX_ENABLED") == "1"


def _text(value: Any) -> str:
    return str(value or "").strip()


class ProphetXScraper(BaseScraper):
    BOOK_NAME = "prophetx"
    MAX_RETRIES = 2
    RETRY_DELAY = 2.0

    def _initialize(self) -> None:
        _load_dotenv()
        self.base_url = (os.getenv("PROPHETX_API_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        self.api = ProphetXClient(
            base_url=self.base_url, affiliate_version=API_VERSION,
            api_key=os.getenv("PROPHETX_API_KEY", "").strip(),
            access_key=os.getenv("PROPHETX_ACCESS_KEY", "").strip(),
            secret_key=os.getenv("PROPHETX_SECRET_KEY", "").strip(),
        )

    async def fetch_feed(self, sport: str) -> dict[str, Any]:
        """Return the raw-capture payload ``{"tournaments", "events", "markets"}`` for ``sport``."""
        async with httpx.AsyncClient(timeout=25.0, headers={"Accept": "application/json"}) as client:
            headers = await self.api.auth_headers(client)
            tournament_payload = await self.api.get_json(
                client, self.api.market_path("get_tournaments"), headers, params={"has_active_events": "true"},
            )
            tournaments = [
                t for t in self.api.tournaments(tournament_payload) if parser.tournament_sport(t) == sport
            ]
            events: list[dict] = []
            for tournament in tournaments:
                tid = _text(tournament.get("id") or tournament.get("tournament_id"))
                if not tid:
                    continue
                event_payload = await self.api.get_json(
                    client, self.api.market_path("get_sport_events"), headers, params={"tournament_id": tid},
                )
                for ev in self.api.events(event_payload):
                    ev.setdefault("tournament_name", _text(tournament.get("name")))
                    ev.setdefault("tournament_id", tournament.get("id"))
                    events.append(ev)

            event_ids = [
                ev.event_id for ev in parser.parse_events(events, sport)
                if ev.status not in parser.SKIP_EVENT_STATUS
            ]
            markets: dict[str, list[dict]] = {}
            for start in range(0, len(event_ids), CHUNK):
                chunk = event_ids[start:start + CHUNK]
                params: Any
                if self.api.api_flavor == "affiliate":
                    params = [("event_ids", eid) for eid in chunk] + [("market_types", MARKET_TYPES)]
                else:
                    params = {"event_ids": ",".join(chunk), "market_types": MARKET_TYPES}
                market_payload = await self.api.get_json(
                    client, self.api.market_path("get_multiple_markets"), headers, params=params,
                )
                for eid, mks in self.api.markets_by_event(market_payload).items():
                    markets.setdefault(eid, []).extend(mks)
        return {"tournaments": tournaments, "events": events, "markets": markets}

    # -- BaseScraper ----------------------------------------------------------------

    async def scrape(
        self, sport: str, market: str | None = None, *,
        capture: Capture | None = None, run_id: str | None = None,
        include_alternates: bool = True, include_live: bool = False,
        **kwargs: Any,
    ) -> list[GameLine]:
        if sport not in parser.TOURNAMENTS:
            raise ValueError(f"unknown sport {sport!r}")
        if not enabled():
            logger.info("[prophetx] disabled via BOOK_PROPHETX_ENABLED=0")
            return []
        payload = await self.fetch_feed(sport)
        scraped_at = datetime.now(timezone.utc)
        if self.raw_store is not None:
            try:
                self.raw_store.put(f"prophetx_{sport}", payload, url=f"{self.base_url}/mm/get_multiple_markets")
            except Exception as e:  # raw capture is best-effort
                logger.warning(f"[prophetx] raw capture failed: {e}")
        lines = parser.parse_payload(
            payload, sport,
            market=market, include_alternates=include_alternates,
            include_live=include_live, scraped_at=scraped_at,
        )
        if self.run_id:
            from dataclasses import replace

            lines = [replace(ln, run_id=self.run_id) for ln in lines]
        n_games = len({ln.game_id for ln in lines})
        logger.info(
            "ProphetX %s: %d tournaments, %d events -> %d games, %d lines",
            sport, len(payload["tournaments"]), len(payload["events"]), n_games, len(lines),
        )
        return lines
