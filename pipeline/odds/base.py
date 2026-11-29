"""Football scraper lifecycle, typed lines and season policy."""

import asyncio
import logging
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import Any, Optional

import pandas as pd

from bookfeeds_core import transport
from pipeline.contracts import GameLine

# Keep existing adapter imports working while the implementations live in the core.
BLOCKED_STATUSES = transport.BLOCKED_STATUSES
BOOK_OFF_VALUES = transport.BOOK_OFF_VALUES
CURL_IMPERSONATE = transport.CURL_IMPERSONATE
REQUEST_ATTEMPTS = transport.REQUEST_ATTEMPTS
REQUEST_BACKOFF_S = transport.REQUEST_BACKOFF_S
RETRYABLE_4XX = transport.RETRYABLE_4XX
TRANSPORT_AUTO = transport.TRANSPORT_AUTO
TRANSPORT_CURL = transport.TRANSPORT_CURL
TRANSPORT_HTTPX = transport.TRANSPORT_HTTPX
TRANSPORTS = transport.TRANSPORTS
Capture = transport.Capture
FatalScrapeError = transport.FatalScrapeError
FetchResult = transport.FetchResult
TransportError = transport.TransportError
backoff_delay = transport.backoff_delay
book_enabled = transport.book_enabled
browser_headers = transport.browser_headers
chrome_major = transport.chrome_major
fetch_json_with_fallback = transport.fetch_json_with_fallback
get_with_retry = transport.get_with_retry
is_retryable_error = transport.is_retryable_error
request_with_retry = transport.request_with_retry
retryable_status = transport.retryable_status
transport_mode = transport.transport_mode

logger = logging.getLogger(__name__)
_DOTENV_LOADED = False


def load_dotenv_once() -> None:
    global _DOTENV_LOADED
    if not _DOTENV_LOADED:
        _DOTENV_LOADED = True
        from utils.env import load_repo_dotenv

        load_repo_dotenv()


# (month, day) windows incl. preseason / bowls / playoffs; outside them zero events is normal.
_SEASON_WINDOWS = {"nfl": ((8, 10), (2, 20)), "cfb": ((8, 20), (1, 25))}


def in_season(sport: str, now: datetime | None = None) -> bool:
    start, end = _SEASON_WINDOWS[sport]
    d = now or datetime.now(timezone.utc)
    md = (d.month, d.day)
    return md >= start or md <= end


def _line_to_dict(line: Any) -> dict:
    if hasattr(line, "as_dict"):
        return line.as_dict()
    if hasattr(line, "to_dict"):
        return line.to_dict()
    from dataclasses import asdict
    return asdict(line)


def _describe_failure(exc: BaseException, limit: int = 200) -> str:
    """``Type: message`` (with the HTTP status for httpx status errors), truncated."""
    text = f"{type(exc).__name__}: {exc}".rstrip(": ")
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if status is not None and str(status) not in text:
        text = f"{text} (HTTP {status})"
    return text[:limit]


class BaseScraper(ABC):
    """Base class all sportsbook scrapers inherit from."""

    BOOK_NAME: str = ""
    MAX_RETRIES: int = 3
    RETRY_DELAY: float = 5.0  # seconds
    DEFAULT_TIMEOUT: float = 30.0
    CLEAR_ERROR_ON_SUCCESS: bool = False

    def __init__(
        self, *, headless: bool = True, raw_store: Any = None,
        run_id: str | None = None, season: int | None = None,
        timeout: float | None = None,
    ) -> None:
        self.headless = headless
        self.raw_store = raw_store
        self.run_id = run_id
        self.season = season
        self.timeout = self.DEFAULT_TIMEOUT if timeout is None else timeout
        self._initialize()

    def _initialize(self) -> None:  # noqa: B027 - optional hook, default is a no-op
        """Initialize book-specific state after the shared constructor options."""

    @property
    def capture(self) -> Capture | None:
        """Callback for API books, using the same raw store as page-based books."""
        return self.raw_store.put if self.raw_store is not None else None

    @abstractmethod
    async def scrape(
        self, sport: str, market: str | None = None, *,
        capture: Capture | None = None, run_id: str | None = None,
        include_alternates: bool = True, include_live: bool = False,
        **kwargs: Any,
    ) -> list[GameLine]:
        """Scrape game lines for ``sport`` (``nfl`` | ``cfb``).

        Args:
            sport: which league to scrape; threaded through every call.
            market: filter to ``ml`` / ``spread`` / ``total``, or None for all.
        """
        ...

    async def scrape_with_retry(self, sport: str, market: Optional[str] = None, **kwargs: Any) -> list[GameLine]:
        """Scrape with retry logic. Wraps scrape() with retries and error handling."""
        last_exc: Optional[BaseException] = None
        for attempt in range(1, self.MAX_RETRIES + 1):
            try:
                logger.info(f"[{self.BOOK_NAME}] {sport} attempt {attempt}/{self.MAX_RETRIES}")
                lines = await self.scrape(sport, market=market, **kwargs)
                if self.CLEAR_ERROR_ON_SUCCESS:
                    self.fetch_errors.pop(sport, None)
                logger.info(f"[{self.BOOK_NAME}] {sport}: got {len(lines)} lines")
                return lines
            except Exception as e:
                if isinstance(e, FatalScrapeError):
                    if not isinstance(getattr(self, "fetch_errors", None), dict):
                        self.fetch_errors = {}
                    self.fetch_errors[sport] = str(e)
                    logger.error(f"[{self.BOOK_NAME}] {sport}: {e}")
                    return []
                last_exc = e
                logger.error(f"[{self.BOOK_NAME}] {sport} attempt {attempt} failed: {e}")
                if attempt < self.MAX_RETRIES:
                    await asyncio.sleep(self.RETRY_DELAY * attempt)
        logger.error(f"[{self.BOOK_NAME}] All {self.MAX_RETRIES} attempts failed")
        if last_exc is not None:
            if not isinstance(getattr(self, "fetch_errors", None), dict):
                self.fetch_errors = {}
            self.fetch_errors[sport] = _describe_failure(last_exc)
        return []

    @staticmethod
    def to_dataframe(lines: list[GameLine]) -> pd.DataFrame:
        """Convert list of GameLine objects to a DataFrame."""
        if not lines:
            return pd.DataFrame()
        return pd.DataFrame([_line_to_dict(ln) for ln in lines])
