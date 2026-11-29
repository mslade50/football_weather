"""Public Betcris league files. League identity and freshness belong to the caller."""

from functools import partial

import httpx

from .transport import get_with_retry, retryable_status

PUBLIC_URL = "https://sportsbook.betcris.com/assets/odds/v1/league/{league}.json"


async def fetch_public_text(
    client: httpx.AsyncClient,
    url: str,
    *,
    attempts: int = 3,
    backoff: float = 2.0,
) -> str:
    response = await get_with_retry(
        client,
        url,
        label="betcris",
        attempts=attempts,
        backoff=backoff,
        send=partial(client.get, url),
        retry_error=lambda exc: (
            not isinstance(exc, httpx.HTTPStatusError) or retryable_status(exc.response.status_code)
        ),
    )
    return response.text


async def revalidate_public_text(client: httpx.AsyncClient, url: str) -> str:
    """Read the same URL once, requesting cache revalidation."""
    response = await client.get(url, headers={"Cache-Control": "no-cache"})
    response.raise_for_status()
    return response.text
