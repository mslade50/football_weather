"""Shared request policy for read-only book feeds."""

import asyncio
import logging
import math
import os
import random
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)
_MODULE_LOGGER = logger  # ``fetch_json_with_fallback`` takes a ``logger`` kwarg that shadows the name
Capture = Callable[[str, Any, str | None], Any]

# --- transport fallback (httpx -> curl_cffi Chrome impersonation) ---------------------
#
# Datacenter IPs (GitHub Actions) get HTTP 403 from Akamai/Cloudflare-fronted book APIs
# that answer fine from residential IPs. curl_cffi replays Chrome's TLS/HTTP2 fingerprint,
# which usually clears those rules. ``BOOK_<NAME>_TRANSPORT`` selects the policy:
#   auto  (default) httpx first, retry via curl_cffi on a bot-block status
#   httpx           httpx only (never fall back)
#   curl            curl_cffi only

TRANSPORT_AUTO = "auto"
TRANSPORT_HTTPX = "httpx"
TRANSPORT_CURL = "curl"
TRANSPORTS = (TRANSPORT_AUTO, TRANSPORT_HTTPX, TRANSPORT_CURL)
CURL_IMPERSONATE = "chrome"  # curl_cffi alias -> newest Chrome build the installed version ships
BLOCKED_STATUSES = frozenset({401, 403, 405, 406, 409, 418, 429})  # bot-block signatures
_FALLBACK_CHROME_MAJOR = 135


BOOK_OFF_VALUES = frozenset({"0", "false", "no", "off"})


def book_enabled(name: str) -> bool:
    """The one ``BOOK_<NAME>_ENABLED`` resolver, used by build selection and every scraper.

    Unset means on. Surrounding whitespace and case are ignored; 0, false, no and
    off disable the book for every book alike.
    """
    value = os.environ.get(f"BOOK_{name.upper()}_ENABLED", "1")
    return value.strip().lower() not in BOOK_OFF_VALUES


def transport_mode(book: str) -> str:
    """Resolve ``BOOK_<BOOK>_TRANSPORT`` (``auto`` | ``httpx`` | ``curl``; default ``auto``)."""
    var = f"BOOK_{book.upper()}_TRANSPORT"
    raw = (os.environ.get(var) or TRANSPORT_AUTO).strip().lower()
    if raw not in TRANSPORTS:
        logger.warning(f"[{book}] {var}={raw!r} not in {TRANSPORTS}; using {TRANSPORT_AUTO}")
        return TRANSPORT_AUTO
    return raw


def chrome_major() -> int:
    """Chrome major version curl_cffi impersonates for the ``chrome`` alias (UA/sec-ch-ua must match)."""
    try:
        from curl_cffi.requests.impersonate import DEFAULT_CHROME

        m = re.match(r"chrome(\d+)", str(DEFAULT_CHROME))
        if m:
            return int(m.group(1))
    except Exception:  # noqa: BLE001 - curl_cffi missing or API drift: fall back to a plausible build
        pass
    return _FALLBACK_CHROME_MAJOR


def browser_headers(
    *,
    origin: str | None = None,
    referer: str | None = None,
    accept: str = "application/json, text/plain, */*",
    fetch_site: str = "same-site",
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    """Realistic Chrome XHR headers (consistent with the curl_cffi impersonation target)."""
    major = chrome_major()
    headers = {
        "Accept": accept,
        "Accept-Language": "en-US,en;q=0.9",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            f"AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
        ),
        "sec-ch-ua": f'"Chromium";v="{major}", "Google Chrome";v="{major}", "Not-A.Brand";v="99"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": fetch_site,
    }
    if origin:
        headers["Origin"] = origin
    if referer:
        headers["Referer"] = referer
    if extra:
        headers.update(extra)
    return headers


@dataclass
class FetchResult:
    payload: Any
    transport: str
    status: int


class TransportError(RuntimeError):
    """Non-2xx from the curl_cffi path (httpx raises its own ``HTTPStatusError``)."""

    def __init__(self, transport: str, status: int, url: str) -> None:
        super().__init__(f"{transport} -> HTTP {status} for {url}")
        self.transport = transport
        self.status = status


def _httpx_client(timeout: float) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=timeout)


def _curl_session(impersonate: str, timeout: float) -> Any:
    from curl_cffi.requests import AsyncSession  # lazy: optional dep, stubbed in tests

    return AsyncSession(impersonate=impersonate, timeout=timeout)


def _short(url: str) -> str:
    return url.split("?", 1)[0]


async def _via_httpx(
    url: str,
    *,
    method: str,
    params: Any,
    headers: Any,
    json_body: Any,
    timeout: float,
    client: httpx.AsyncClient | None,
) -> tuple[int, Any]:
    own = client is None
    client = client or _httpx_client(timeout)
    try:
        resp = await client.request(method, url, params=params, headers=headers, json=json_body)
        resp.raise_for_status()
        return resp.status_code, resp.json()
    finally:
        if own:
            await client.aclose()


async def _via_curl(
    url: str,
    *,
    method: str,
    params: Any,
    headers: Any,
    json_body: Any,
    timeout: float,
    impersonate: str,
) -> tuple[int, Any]:
    async with _curl_session(impersonate, timeout) as session:
        resp = await session.request(method, url, params=params, headers=headers, json=json_body)
        status = int(resp.status_code)
        if status >= 400:
            raise TransportError(TRANSPORT_CURL, status, _short(url))
        return status, resp.json()


async def fetch_json_with_fallback(
    url: str,
    *,
    method: str = "GET",
    params: Any = None,
    headers: dict[str, str] | None = None,
    json_body: Any = None,
    timeout: float = 20.0,
    label: str = "",
    logger: logging.Logger | None = None,
    mode: str | None = None,
    client: httpx.AsyncClient | None = None,
    curl_headers: dict[str, str] | None = None,
    impersonate: str = CURL_IMPERSONATE,
) -> FetchResult:
    """GET/POST ``url`` and return parsed JSON plus the transport that succeeded.

    ``mode`` defaults to ``transport_mode(label)``. In ``auto`` a bot-block status from
    httpx (403 & co.) is retried once through curl_cffi with Chrome impersonation;
    ``curl_headers`` (default ``headers``) lets the caller send a fuller browser header
    set on that path. Raw capture stays with the caller (payload returned verbatim).
    """
    log = logger or _MODULE_LOGGER
    mode = mode or transport_mode(label)
    if mode != TRANSPORT_CURL:
        try:
            status, payload = await _via_httpx(
                url,
                method=method,
                params=params,
                headers=headers,
                json_body=json_body,
                timeout=timeout,
                client=client,
            )
            log.info(f"[{label}] {method} {_short(url)} -> {status} via httpx")
            return FetchResult(payload, TRANSPORT_HTTPX, status)
        except httpx.HTTPStatusError as e:
            status = e.response.status_code
            if mode != TRANSPORT_AUTO or status not in BLOCKED_STATUSES:
                raise
            log.warning(
                f"[{label}] httpx -> HTTP {status} (bot-block signature); "
                f"retrying via curl_cffi impersonate={impersonate}"
            )
    status, payload = await _via_curl(
        url,
        method=method,
        params=params,
        headers=curl_headers or headers,
        json_body=json_body,
        timeout=timeout,
        impersonate=impersonate,
    )
    log.info(f"[{label}] {method} {_short(url)} -> {status} via curl_cffi ({impersonate})")
    return FetchResult(payload, TRANSPORT_CURL, status)


# --- shared retrying request -------------------------------------------

RETRYABLE_4XX = frozenset({408, 429})
REQUEST_ATTEMPTS = 3
REQUEST_BACKOFF_S = 1.0


def retryable_status(status: int) -> bool:
    """5xx and 408/429 are transient; every other 4xx (403, 401, 404...) is final."""
    return status >= 500 or status in RETRYABLE_4XX


def is_retryable_error(exc: BaseException) -> bool:
    """Timeouts / connection errors / 5xx / 408 / 429 retry; other HTTP statuses do not."""
    if isinstance(exc, httpx.HTTPStatusError):
        return retryable_status(exc.response.status_code)
    if isinstance(exc, TransportError):
        return retryable_status(exc.status)
    return isinstance(exc, httpx.TransportError)  # timeouts, connect/read/protocol errors


class FatalScrapeError(RuntimeError):
    """A rejected/configuration request that retrying the whole scrape cannot fix."""


def backoff_delay(attempt: int, base: float = REQUEST_BACKOFF_S) -> float:
    """Linear backoff with +-50% jitter so concurrent books do not retry in lockstep."""
    return base * attempt * (0.5 + random.random())


async def request_with_retry(
    client: Any,
    method: str,
    url: str,
    *,
    label: str = "",
    attempts: int = REQUEST_ATTEMPTS,
    backoff: float = REQUEST_BACKOFF_S,
    raise_status: bool = True,
    send: Callable[[], Awaitable[httpx.Response]] | None = None,
    before_attempt: Callable[[], Awaitable[None]] | None = None,
    retry_status: Callable[[int], bool] = retryable_status,
    retry_error: Callable[[BaseException], bool] = is_retryable_error,
    retry_after_cap: float | None = None,
    **kwargs: Any,
) -> httpx.Response:
    """``client.request`` with retry on 5xx/408/429/timeouts/connection errors.

    Headers, auth and timeouts stay whatever the caller configured on ``client`` /
    ``kwargs``; raw capture stays with the caller (the response is returned verbatim).
    With ``raise_status=False`` a final non-2xx response is returned instead of raised
    (for callers that map 401 to their own error).

    ``send`` adapts a client's get-only interface; ``before_attempt`` preserves
    per-book pacing. Retry-After uses a one-second default and a 0..cap clamp
    when enabled. Status and exception predicates keep narrower policies (such
    as retrying only 429 responses, with no transport retries) explicit.
    """
    for attempt in range(1, attempts + 1):
        try:
            if before_attempt is not None:
                await before_attempt()
            resp = await send() if send is not None else await client.request(method, url, **kwargs)
            # Some get-only transports expose only raise_for_status and text.
            status = getattr(resp, "status_code", 200)
            if attempt < attempts and retry_status(status):
                _MODULE_LOGGER.warning(f"[{label}] {method} {_short(url)} -> HTTP {status}; retry {attempt}/{attempts}")
                if retry_after_cap is None:
                    delay = backoff_delay(attempt, backoff)
                else:
                    try:
                        delay = float(resp.headers.get("Retry-After") or "1")
                    except ValueError:
                        delay = 1.0
                    if math.isnan(delay):
                        delay = 1.0
                    delay = min(max(delay, 0.0), retry_after_cap)
                await asyncio.sleep(delay)
                continue
            if raise_status:
                resp.raise_for_status()
            return resp
        except Exception as e:  # noqa: BLE001
            if attempt >= attempts or isinstance(e, FatalScrapeError) or not retry_error(e):
                raise
            _MODULE_LOGGER.warning(f"[{label}] {method} {_short(url)} {type(e).__name__}; retry {attempt}/{attempts}")
            await asyncio.sleep(backoff_delay(attempt, backoff))
    raise RuntimeError("unreachable")  # pragma: no cover


async def get_with_retry(client: Any, url: str, **kwargs: Any) -> httpx.Response:
    return await request_with_retry(client, "GET", url, **kwargs)


class RequestPacer:
    """Space starts within one async client/loop, even when requests overlap."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._clock = clock
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._next_at = 0.0

    def defer(self, seconds: float) -> None:
        """Extend this loop's shared cooldown without moving it earlier."""
        clock = self._clock or asyncio.get_running_loop().time
        self._next_at = max(self._next_at, clock() + seconds)

    async def wait(self, interval: float) -> None:
        async with self._lock:
            clock = self._clock or asyncio.get_running_loop().time
            sleep = self._sleep or asyncio.sleep
            while (delay := self._next_at - clock()) > 0:
                await sleep(delay)
            self._next_at = clock() + max(0.0, interval)
