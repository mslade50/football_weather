"""Read-only Kalshi requests with caller-supplied series identity."""

from collections.abc import AsyncIterator
from typing import Any

import httpx

from .transport import get_with_retry

API_BASE = "https://api.elections.kalshi.com/trade-api/v2"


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
    """Yield open nested event lists. A nonterminal traversal must fail visibly."""
    cursor = None
    seen = set()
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
        events = data.get("events") if isinstance(data, dict) else None
        cursor = data.get("cursor") if isinstance(data, dict) else None
        if (not isinstance(events, list) or any(not isinstance(event, dict) for event in events)
                or not isinstance(cursor, str)):
            raise ValueError(f"Kalshi event pagination: malformed page (series={series_ticker})")
        if cursor in seen:
            raise ValueError(f"Kalshi event pagination: repeated cursor (series={series_ticker})")
        yield events
        if not cursor:
            return
        seen.add(cursor)
    raise ValueError(f"Kalshi event pagination: exceeded {max_pages} pages (series={series_ticker})")
