"""Read-only Polymarket US public gateway requests."""

from collections.abc import AsyncIterator, Callable

import httpx

from .transport import get_with_retry

BASE_URL = "https://gateway.polymarket.us"


async def event_pages(
    client: httpx.AsyncClient,
    url: str,
    *,
    page_size: int = 20,
    max_pages: int = 50,
    capture: Callable[[int, httpx.Response], None] | None = None,
) -> AsyncIterator[list[dict]]:
    """Yield raw list rows; callers keep the latest version of overlapping IDs."""
    seen = set()
    for page in range(max_pages):
        response = await get_with_retry(
            client,
            url,
            label="polymarket_us",
            params={"limit": page_size, "offset": page * page_size},
        )
        if capture is not None:
            capture(page, response)
        batch = response.json().get("events")
        if not isinstance(batch, list):
            raise ValueError("Polymarket US response missing events")
        ids = {e.get("id") for e in batch}
        if None in ids or "" in ids:
            raise ValueError("Polymarket US pagination omitted event IDs")
        if len(batch) >= page_size and ids <= seen:
            raise ValueError("Polymarket US pagination repeated without progress")
        yield batch
        if len(batch) < page_size:
            return
        seen.update(ids)
    raise ValueError("Polymarket US pagination exceeded safety limit")


async def event_document(client: httpx.AsyncClient, slug: str, *, base_url: str = BASE_URL) -> httpx.Response:
    """Fetch the document for a provider slug, already validated/encoded by the caller."""
    return await get_with_retry(client, f"{base_url}/v1/events/slug/{slug}", label="polymarket_us")
