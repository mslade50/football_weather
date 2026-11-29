"""Read-only ProphetX partner authentication, routes and response envelopes."""

from typing import Any

import httpx

from .transport import FatalScrapeError, get_with_retry, request_with_retry

DEFAULT_BASE_URL = "https://cash.api.prophetx.co/partner"


class ProphetXConfigError(FatalScrapeError):
    """Raised when the supported API has not been configured."""


def _text(value: Any) -> str:
    return str(value or "").strip()


class ProphetXClient:
    def __init__(
        self,
        *,
        base_url: str = DEFAULT_BASE_URL,
        affiliate_version: str = "v3",
        mm_version: str | None = None,
        api_key: str = "",
        access_key: str = "",
        secret_key: str = "",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.affiliate_version = affiliate_version
        self.mm_version = mm_version
        self.api_key = api_key
        self.access_key = access_key
        self.secret_key = secret_key
        # A complete key pair takes precedence over an affiliate key.
        self.api_flavor = "mm" if access_key and secret_key else "affiliate"

    async def auth_headers(self, client: httpx.AsyncClient) -> dict[str, str]:
        if self.access_key and self.secret_key:
            response = await request_with_retry(
                client,
                "POST",
                f"{self.base_url}/auth/login",
                label="prophetx",
                raise_status=False,
                json={"access_key": self.access_key, "secret_key": self.secret_key},
            )
            if response.status_code == 401:
                raise ProphetXConfigError("ProphetX API credentials were rejected")
            response.raise_for_status()
            token = _text(response.json().get("data", {}).get("access_token"))
            if not token:
                raise ProphetXConfigError("ProphetX login response did not contain an access token")
            return {"Authorization": f"Bearer {token}"}
        if self.api_key:
            return {"Authorization": self.api_key}
        raise ProphetXConfigError(
            "ProphetX Market Data API is not configured; set PROPHETX_API_KEY "
            "or PROPHETX_ACCESS_KEY and PROPHETX_SECRET_KEY"
        )

    def market_path(self, operation: str) -> str:
        version = self.affiliate_version if self.api_flavor == "affiliate" else self.mm_version
        prefix = f"/{version}" if version and operation == "get_multiple_markets" else ""
        return f"{prefix}/{self.api_flavor}/{operation}"

    async def get_json(
        self,
        client: httpx.AsyncClient,
        path: str,
        headers: dict[str, str],
        params: Any = None,
    ) -> dict:
        response = await get_with_retry(
            client,
            f"{self.base_url}/{path.lstrip('/')}",
            label="prophetx",
            raise_status=False,
            headers=headers,
            params=params,
        )
        if response.status_code == 401:
            raise ProphetXConfigError("ProphetX Market Data API authorization failed")
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError(f"ProphetX {path} returned a non-object response")
        return payload

    @staticmethod
    def tournaments(payload: dict) -> list[dict]:
        data = payload.get("data", {})
        if isinstance(data, list):
            return data
        rows = data.get("tournaments", []) if isinstance(data, dict) else []
        return rows if isinstance(rows, list) else []

    @staticmethod
    def events(payload: dict) -> list[dict]:
        data = payload.get("data", {})
        if isinstance(data, list):
            return data
        if not isinstance(data, dict):
            return []
        rows = data.get("sport_events") or data.get("events") or []
        return rows if isinstance(rows, list) else []

    @staticmethod
    def markets_by_event(payload: dict) -> dict[str, list[dict]]:
        data = payload.get("data", {})
        if isinstance(data, dict):
            return {str(eid): mks for eid, mks in data.items() if isinstance(mks, list)}
        if not isinstance(data, list):
            return {}
        out: dict[str, list[dict]] = {}
        for item in data:
            if not isinstance(item, dict):
                continue
            if isinstance(item.get("markets"), list):
                eid = _text(item.get("eventId") or item.get("event_id"))
                out.setdefault(eid, []).extend(item["markets"])
            else:
                eid = _text(item.get("event_id") or item.get("eventId"))
                out.setdefault(eid, []).append(item)
        return out
