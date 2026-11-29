"""Novig football lines from the official REST catalog.

The public GraphQL host (``api.novig.us/v1/graphql``) answers GitHub Actions
with HTTP 403. Novig's odds-screen docs replace that feed with the
unauthenticated catalog at ``api.novig.com/v3/public/catalog``: list the
league's events and markets, then read each market's order book. The price
for an outcome is one minus the best bid on the other outcome. The catalog
throttles each IP, so book reads are paced and a spread or total ladder is
read from the middle outward until the two-sided price nearest 50 cents is
in hand. Far alternates are left unread.

When that catalog returns 401 or 403 and ``NOVIG_CLIENT_ID`` plus
``NOVIG_CLIENT_SECRET`` are set, the scraper uses the NBX client-credentials
API instead (``POST /nbx/v1/auth/emm-token``, then open markets and
per-event books). Those two names are the GitHub secrets the pipeline passes
through. They are not required while the public catalog answers. This module
does not impersonate a browser.

Parsing lives in ``pipeline/odds/parsers/novig.py``. The raw capture is the
verbatim catalog pages (or the verbatim NBX payloads).
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timezone
from typing import Any

import httpx

from bookfeeds_core.novig import (
    CATALOG_ROOT,
    EVENT_MARKETS_URL,
    OPEN_MARKETS_URL,
    TOKEN_URL,
    NovigCatalogRejected,
    NovigClient,
)
from bookfeeds_core.transport import RequestPacer
from pipeline.contracts import GameLine
from pipeline.odds.base import BaseScraper, Capture, book_enabled
from pipeline.odds.base import load_dotenv_once as _load_dotenv
from pipeline.odds.parsers import novig as novig_parser

logger = logging.getLogger(__name__)

PUBLIC_HEADERS = {
    "Accept": "application/json",
    "User-Agent": "football-weather/novig-catalog",
}
PAGE_LIMIT = 5000
MAX_PAGES = 8
# The public catalog answers 429 after a short burst (about two requests a
# second sustained). This gap is between book-read starts. 275s is inside
# the pipeline's 300s per-book timeout, so a slow league returns the lines
# already read instead of being cancelled with nothing.
BOOK_MIN_INTERVAL_S = 0.5
BOOK_DEADLINE_S = 275.0
BOOK_429_ATTEMPTS = 8
# Stop walking a ladder once this many strikes have been read. The listed
# strikes are centered on the game, so the two-sided 50 cent pair is near
# the middle; the cap is what keeps a noisy book from reading every wing.
MAX_LADDER_PROBES = 9
BALANCED_BOOK = 0.12
MARKET_TYPES = ("MONEY", "SPREAD", "TOTAL")


def nbx_credentials() -> tuple[str, str] | None:
    """``NOVIG_CLIENT_ID`` and ``NOVIG_CLIENT_SECRET``, or None when either is unset."""
    _load_dotenv()
    client_id = os.environ.get("NOVIG_CLIENT_ID", "").strip()
    secret = os.environ.get("NOVIG_CLIENT_SECRET", "").strip()
    if client_id and secret:
        return client_id, secret
    return None


def quote_balance(market: dict[str, Any], book: dict[str, Any] | None) -> float | None:
    """How far a two-sided book is from a 50 cent pair. Lower is closer.

    A one-sided book scores above 1 so it never beats a two-sided pair.
    ``None`` means the book has no taker price.
    """
    market_type = market.get("marketType")
    outcomes = [o for o in market.get("outcomes") or [] if isinstance(o, dict) and o.get("outcomeId")]
    if market_type not in ("SPREAD", "TOTAL") or len(outcomes) != 2:
        return None
    strike = novig_parser._num(market.get("strike"))
    prices = novig_parser.taker_prices([str(o["outcomeId"]) for o in outcomes], book)
    sided: dict[str, float] = {}
    for outcome in outcomes:
        side = novig_parser._public_side(market_type, outcome, strike, {}, "", "")
        price = prices.get(str(outcome["outcomeId"]))
        if side and price is not None:
            sided[side] = price
    needed = ("home", "away") if market_type == "SPREAD" else ("over", "under")
    have = [sided[side] for side in needed if side in sided]
    if len(have) == 2:
        return max(abs(price - 0.5) for price in have)
    if len(have) == 1:
        return 1.0 + abs(have[0] - 0.5)
    return None


class NovigScraper(BaseScraper):
    BOOK_NAME = "novig"
    CLEAR_ERROR_ON_SUCCESS = True

    def _initialize(self) -> None:
        self.min_interval = BOOK_MIN_INTERVAL_S
        self.last_transport: str | None = None
        self.fetch_errors: dict[str, str] = {}
        self.book_observed_at: dict[str, str] = {}
        self._book_pacer = RequestPacer()
        self._book_deadline: float | None = None

    async def _pace_book(self) -> None:
        if self.min_interval > 0:
            await self._book_pacer.wait(self.min_interval)

    async def _book_json(self, client: httpx.AsyncClient, market_id: str) -> dict[str, Any]:
        api = NovigClient(client, timeout=self.timeout, public_headers=PUBLIC_HEADERS)
        payload = await api.book(
            market_id, before_attempt=self._pace_book, attempts=BOOK_429_ATTEMPTS, catalog_root=CATALOG_ROOT,
        )
        if payload is None:
            return {"marketId": market_id, "orders": {}}
        self.book_observed_at[market_id] = datetime.now(timezone.utc).isoformat()
        return payload

    def _past_book_deadline(self) -> bool:
        if self._book_deadline is None:
            return False
        return asyncio.get_running_loop().time() >= self._book_deadline

    async def _ladder_books(
        self, client: httpx.AsyncClient, markets: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Walk from the middle strike to the local two-sided pair nearest 50 cents.

        Listed strikes sit around the game line, so the balanced book is near
        the middle. Each step reads that strike's neighbors and moves to the
        closer one. The far wings are not read.
        """
        ordered = [
            market for market in markets
            if market.get("marketId") and novig_parser._num(market.get("strike")) is not None
        ]
        ordered.sort(key=lambda market: novig_parser._num(market.get("strike")) or 0.0)
        books: dict[str, Any] = {}
        if not ordered:
            return books
        scores: dict[int, float | None] = {}

        async def score(index: int) -> None:
            if index in scores or self._past_book_deadline():
                return
            market = ordered[index]
            market_id = str(market["marketId"])
            book = await self._book_json(client, market_id)
            books[market_id] = book
            scores[index] = quote_balance(market, book)

        def best_of(indexes: list[int]) -> int | None:
            ranked = [index for index in indexes if scores.get(index) is not None]
            if not ranked:
                return None
            return min(ranked, key=lambda index: (scores[index], abs(index - start)))

        start = (len(ordered) - 1) // 2
        current = start
        await score(current)
        for _ in range(MAX_LADDER_PROBES):
            if self._past_book_deadline():
                break
            window = [index for index in (current - 1, current, current + 1) if 0 <= index < len(ordered)]
            for index in window:
                await score(index)
            best = best_of(window)
            if best is None:
                found: int | None = None
                for radius in range(2, 5):
                    for index in (start - radius, start + radius):
                        if 0 <= index < len(ordered):
                            await score(index)
                            if scores.get(index) is not None:
                                found = index
                                break
                    if found is not None or self._past_book_deadline():
                        break
                if found is None:
                    break
                current = found
                continue
            if best == current:
                break
            neighbors = [index for index in (best - 1, best + 1) if 0 <= index < len(ordered)]
            current = best
            if scores[best] is not None and scores[best] <= BALANCED_BOOK and all(
                index in scores for index in neighbors
            ):
                break
        return books

    async def _fetch_books(
        self, client: httpx.AsyncClient, markets: list[dict[str, Any]],
    ) -> dict[str, Any]:
        books: dict[str, Any] = {}
        groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for market in markets:
            market_type = str(market.get("marketType") or "")
            event_id = str(market.get("eventId") or "")
            if market_type == "MONEY" and market.get("marketId"):
                market_id = str(market["marketId"])
                books[market_id] = await self._book_json(client, market_id)
                continue
            if market_type in ("SPREAD", "TOTAL"):
                groups.setdefault((event_id, market_type), []).append(market)
        for group in groups.values():
            books.update(await self._ladder_books(client, group))
        return books

    async def _fetch_public(self, client: httpx.AsyncClient, sport: str) -> dict[str, Any]:
        league = novig_parser.LEAGUE_BY_SPORT[sport]
        api = NovigClient(client, timeout=self.timeout, public_headers=PUBLIC_HEADERS)
        event_pages = await api.catalog_pages(
            f"{CATALOG_ROOT}/events", {"league": league, "limit": PAGE_LIMIT}, max_pages=MAX_PAGES,
        )
        market_pages = await api.catalog_pages(
            f"{CATALOG_ROOT}/markets",
            {"league": league, "marketType": ",".join(MARKET_TYPES), "limit": PAGE_LIMIT},
            max_pages=MAX_PAGES,
        )
        game_ids = novig_parser.public_game_event_ids(event_pages)
        markets: list[dict[str, Any]] = []
        for page in market_pages:
            for market in page.get("items") or []:
                if not isinstance(market, dict):
                    continue
                if str(market.get("eventId") or "") not in game_ids:
                    continue
                if market.get("marketType") not in MARKET_TYPES or market.get("status") not in (None, "OPEN"):
                    continue
                if market.get("marketId"):
                    markets.append(market)
        self._book_deadline = asyncio.get_running_loop().time() + BOOK_DEADLINE_S
        books = await self._fetch_books(client, markets)
        if self._past_book_deadline():
            logger.warning(
                "[novig] %s stopped at the book-read deadline with %s books", sport, len(books),
            )
        logger.info(
            "[novig] %s public catalog: %s event page(s), %s market page(s), %s books",
            sport, len(event_pages), len(market_pages), len(books),
        )
        return {"source": "public", "events": event_pages, "markets": market_pages, "books": books,
                "book_observed_at": dict(self.book_observed_at)}

    async def _fetch_nbx(self, client: httpx.AsyncClient, sport: str) -> dict[str, Any]:
        api = NovigClient(client, timeout=self.timeout)
        token = await api.access_token(nbx_credentials(), token_url=TOKEN_URL)
        headers = {"Accept": "application/json", "Authorization": f"Bearer {token}"}
        league = novig_parser.LEAGUE_BY_SPORT[sport]
        open_markets: dict[str, list] = {}
        for market_type in MARKET_TYPES:
            open_markets[market_type] = await api.nbx_rows(
                OPEN_MARKETS_URL, headers, {"league": league, "marketType": market_type},
            )
        event_ids: list[str] = []
        seen: set[str] = set()
        for rows in open_markets.values():
            for market in rows:
                if not isinstance(market, dict):
                    continue
                event = market.get("event") if isinstance(market.get("event"), dict) else {}
                event_id = str(market.get("eventId") or event.get("id") or "")
                if event_id and event_id not in seen:
                    seen.add(event_id)
                    event_ids.append(event_id)
        event_books: dict[str, list] = {}
        event_observed_at: dict[str, str] = {}
        sem = asyncio.Semaphore(8)

        async def one(event_id: str) -> None:
            async with sem:
                event_books[event_id] = await api.nbx_rows(
                    f"{EVENT_MARKETS_URL}/{event_id}", headers, {"currency": "CASH"},
                )
                event_observed_at[event_id] = datetime.now(timezone.utc).isoformat()

        if event_ids:
            await asyncio.gather(*(one(event_id) for event_id in event_ids))
        logger.info("[novig] %s NBX: %s events", sport, len(event_ids))
        return {"source": "nbx", "open_markets": open_markets, "event_books": event_books,
                "event_observed_at": event_observed_at}

    async def fetch_raw(self, sport: str) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            try:
                payload = await self._fetch_public(client, sport)
                self.last_transport = "httpx"
                return payload
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                if status not in (401, 403):
                    raise
                if nbx_credentials() is None:
                    raise NovigCatalogRejected(
                        f"Novig public catalog returned HTTP {status}. "
                        "Browser impersonation is not used. "
                        "Set NOVIG_CLIENT_ID and NOVIG_CLIENT_SECRET to use the NBX API."
                    ) from exc
                logger.warning("[novig] public catalog HTTP %s; trying NBX", status)
                payload = await self._fetch_nbx(client, sport)
                self.last_transport = "nbx"
                return payload

    async def scrape(
        self, sport: str, market: str | None = None, *,
        capture: Capture | None = None, run_id: str | None = None,
        include_alternates: bool = True, include_live: bool = False,
        **kwargs: Any,
    ) -> list[GameLine]:
        capture = self.capture if capture is None else capture
        run_id = self.run_id if run_id is None else run_id
        del kwargs
        self.book_observed_at = {}
        if not book_enabled("novig"):
            logger.info("[novig] disabled via BOOK_NOVIG_ENABLED=0")
            return []
        data = await self.fetch_raw(sport)
        if capture is not None:
            capture(f"novig_{sport}", data, CATALOG_ROOT if data.get("source") == "public" else OPEN_MARKETS_URL)
        scraped_at = datetime.now(timezone.utc)
        lines = novig_parser.parse(data, sport, scraped_at=scraped_at, run_id=run_id)
        if market:
            lines = [ln for ln in lines if ln.market == market]
        n_games = len({ln.game_id for ln in lines})
        logger.info(
            f"[novig] {sport}: {n_games} games with prices, {len(lines)} lines (via {self.last_transport})"
        )
        return lines


__all__ = [
    "NovigScraper", "NovigCatalogRejected", "CATALOG_ROOT", "TOKEN_URL", "OPEN_MARKETS_URL",
    "PUBLIC_HEADERS", "nbx_credentials", "quote_balance",
]
