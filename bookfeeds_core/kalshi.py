"""Read-only Kalshi requests with caller-supplied series identity."""

import logging
from collections.abc import AsyncIterator
from typing import Any

import httpx

from .transport import get_with_retry

API_BASE = "https://api.elections.kalshi.com/trade-api/v2"
logger = logging.getLogger(__name__)


async def series_metadata(client: httpx.AsyncClient, series_ticker: str, *, base_url: str = API_BASE) -> Any:
    response = await get_with_retry(client, f"{base_url}/series/{series_ticker}", label="kalshi")
    return response.json()


async def event_pages(
    client: httpx.AsyncClient,
    series_ticker: str,
    *,
    base_url: str = API_BASE,
    page_limit: int = 200,
    max_pages: int = 50,
) -> AsyncIterator[list[dict]]:
    """Yield open nested event lists. Stop at a short page, terminal or repeated cursor."""
    cursor = None
    for _ in range(max_pages):
        params: dict[str, Any] = {
            "limit": page_limit,
            "status": "open",
            "series_ticker": series_ticker,
            "with_nested_markets": "true",
        }
        if cursor:
            params["cursor"] = cursor
        response = await get_with_retry(client, f"{base_url}/events", label="kalshi", params=params, backoff=1.5)
        data = response.json()
        events = data.get("events", [])
        yield events
        previous, cursor = cursor, data.get("cursor")
        if not cursor or len(events) < page_limit or cursor == previous:
            return
    logger.warning("Kalshi event pagination hit %s-page cap (series=%s)", max_pages, series_ticker)
