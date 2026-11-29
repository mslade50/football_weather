"""Novig's HTTP-only public catalog and authenticated read-only NBX requests."""

import logging
from collections.abc import Awaitable, Callable
from decimal import Decimal, InvalidOperation
from functools import partial
from typing import Any

import httpx

from .transport import FatalScrapeError, get_with_retry, request_with_retry

CATALOG_ROOT = "https://api.novig.com/v3/public/catalog"
TOKEN_URL = "https://api.novig.com/nbx/v1/auth/emm-token"
OPEN_MARKETS_URL = "https://api.novig.com/nbx/v2/emm/markets/open"
EVENT_MARKETS_URL = "https://api.novig.com/nbx/v2/emm/events/getMarketsByEvent"
PUBLIC_HEADERS = {"Accept": "application/json"}
logger = logging.getLogger(__name__)


def funded_bid_levels(rows: Any) -> list[tuple[int, int]]:
    """Return (price in thousandths, whole contracts) on the native Novig grid."""
    levels = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        try:
            price = Decimal(str(row.get("price")))
            quantity = Decimal(str(row.get("qty", row.get("quantity"))))
            if not 0 < price < 1 or not quantity.is_finite() or quantity <= 0:
                continue
        except InvalidOperation:
            continue
        tick = price * 1000
        if (tick != tick.to_integral_value() or quantity != quantity.to_integral_value()
                or (50 < tick < 950 and tick % 5)):
            continue
        levels.append((int(tick), int(quantity)))
    return levels


class NovigCatalogRejected(FatalScrapeError):
    """The official catalog refused the request and no NBX credentials could take over."""


class NovigClient:
    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        timeout: float = 30.0,
        public_headers: dict[str, str] | None = None,
    ) -> None:
        self.client = client
        self.timeout = timeout
        self.public_headers = PUBLIC_HEADERS if public_headers is None else public_headers

    async def _get_json(self, url: str, params: dict[str, Any]) -> dict[str, Any]:
        response = await get_with_retry(
            self.client,
            url,
            label="novig",
            headers=self.public_headers,
            params=params,
            timeout=self.timeout,
        )
        payload = response.json()
        if not isinstance(payload, dict):
            raise RuntimeError(f"Novig {url} returned a non-object response")
        return payload

    async def catalog_pages(
        self,
        url: str,
        params: dict[str, Any],
        *,
        max_pages: int = 8,
    ) -> list[dict[str, Any]]:
        """Require complete cursor pagination and a list of items in every page."""
        pages: list[dict[str, Any]] = []
        after: str | None = None
        for _ in range(max_pages):
            query = dict(params)
            if after:
                query["after"] = after
            page = await self._get_json(url, query)
            if not isinstance(page.get("items"), list):
                raise RuntimeError(f"Novig catalog page is missing items: {url}")
            pages.append(page)
            nxt = page.get("next")
            if not nxt:
                return pages
            after = str(nxt)
        raise RuntimeError(f"Novig catalog still had another page after {max_pages}; refusing truncated data")

    async def book(
        self,
        market_id: str,
        *,
        before_attempt: Callable[[], Awaitable[None]] | None = None,
        attempts: int = 8,
        retry_after_cap: float = 8.0,
        catalog_root: str = CATALOG_ROOT,
    ) -> dict[str, Any] | None:
        """Retry only HTTP 429. Unavailable books have no fresh observation."""
        url = f"{catalog_root}/markets/{market_id}/book"
        response = await get_with_retry(
            self.client,
            url,
            label="novig",
            attempts=attempts,
            raise_status=False,
            send=partial(
                self.client.get, url, headers=self.public_headers, params={"depth": "1"}, timeout=self.timeout
            ),
            before_attempt=before_attempt,
            retry_status=lambda status: status == 429,
            retry_error=lambda exc: False,
            retry_after_cap=retry_after_cap,
        )
        if response.status_code in (404, 429):
            if response.status_code == 429:
                logger.warning("[novig] book %s still HTTP 429; leaving it empty", market_id)
            return None
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise RuntimeError(f"Novig {url} returned a non-object response")
        return payload

    async def access_token(
        self,
        creds: tuple[str, str] | None,
        *,
        token_url: str = TOKEN_URL,
    ) -> str:
        if creds is None:
            raise NovigCatalogRejected(
                "Novig NBX credentials are not set. Set NOVIG_CLIENT_ID and NOVIG_CLIENT_SECRET."
            )
        client_id, secret = creds
        response = await request_with_retry(
            self.client,
            "POST",
            token_url,
            label="novig",
            raise_status=False,
            timeout=self.timeout,
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            json={"grant_type": "client_credentials", "client_id": client_id, "client_secret": secret},
        )
        if response.status_code != 200:
            raise NovigCatalogRejected(
                f"Novig rejected NOVIG_CLIENT_ID/NOVIG_CLIENT_SECRET (HTTP {response.status_code})."
            )
        body = response.json()
        token = ""
        if isinstance(body, dict):
            data = body.get("data") if isinstance(body.get("data"), dict) else {}
            token = str(body.get("access_token") or body.get("token") or data.get("access_token") or "").strip()
        if not token:
            raise NovigCatalogRejected("Novig token response did not contain an access token.")
        return token

    async def nbx_rows(self, url: str, headers: dict[str, str], params: dict) -> list:
        response = await request_with_retry(
            self.client,
            "GET",
            url,
            label="novig",
            headers=headers,
            params=params,
            raise_status=False,
            timeout=self.timeout,
        )
        if response.status_code in (401, 403):
            raise NovigCatalogRejected(f"Novig NBX returned HTTP {response.status_code} for {url}.")
        if response.status_code == 404:
            return []
        response.raise_for_status()
        payload = response.json()
        if isinstance(payload, dict):
            payload = payload.get("data") or payload.get("markets") or payload.get("items") or []
        if not isinstance(payload, list):
            raise RuntimeError(f"Novig NBX {url} returned a non-list response")
        return payload
