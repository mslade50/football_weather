"""Portable offline contracts for the clients, fee precision and native evidence."""

import asyncio
import hashlib
import json
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from bookfeeds_core import betcris, evidence, fees, kalshi, novig, polymarket_us, prophetx, transport

FIXTURES = Path(__file__).parent / "fixtures"
OBSERVED_AT = "2026-10-02T20:32:00Z"


def load(provider):
    return json.loads((FIXTURES / f"{provider}.json").read_bytes())


def client_for(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_betcris_preserves_http_bytes_and_revalidates_the_same_url():
    raw = (FIXTURES / "betcris.json").read_bytes()
    url = betcris.PUBLIC_URL.format(league=900)
    requests = []

    def handler(request):
        requests.append((request.method, str(request.url), request.headers.get("cache-control")))
        return httpx.Response(200, content=raw)

    async def fetch():
        async with client_for(handler) as client:
            return await betcris.fetch_public_text(client, url), await betcris.revalidate_public_text(client, url)

    first, refreshed = asyncio.run(fetch())
    assert first.encode() == refreshed.encode() == raw
    assert requests == [("GET", url, None), ("GET", url, "no-cache")]
    assert json.loads(first)["feed_fetched_at"] == "2026-10-02T20:22:02Z"


@pytest.mark.parametrize("flavor", ["affiliate", "mm"])
def test_prophetx_auth_routes_and_market_envelopes(flavor):
    feed = load("prophetx")
    auth = {"api_key": "fixture-key"}
    if flavor == "mm":
        auth.update(access_key="fixture-access", secret_key="fixture-secret")
    api = prophetx.ProphetXClient(**auth, affiliate_version="v3", mm_version="v4")
    version = "v3" if flavor == "affiliate" else "v4"
    routes = {
        f"/partner/{flavor}/get_tournaments": "tournaments",
        f"/partner/{flavor}/get_sport_events": "events",
        f"/partner/{version}/{flavor}/get_multiple_markets": f"{flavor}_markets",
    }
    visited = []

    def handler(request):
        path = request.url.path
        visited.append(path)
        if path == "/partner/auth/login":
            assert request.method == "POST"
            assert json.loads(request.content) == {"access_key": "fixture-access", "secret_key": "fixture-secret"}
            return httpx.Response(200, json=feed["login"])
        assert request.method == "GET"
        expected = "fixture-key" if flavor == "affiliate" else "Bearer fixture-access-token"
        assert request.headers["Authorization"] == expected
        return httpx.Response(200, json=feed[routes[path]])

    async def fetch():
        async with client_for(handler) as client:
            headers = await api.auth_headers(client)
            return [
                await api.get_json(client, api.market_path(op), headers)
                for op in ("get_tournaments", "get_sport_events", "get_multiple_markets")
            ]

    tournaments, events, markets = asyncio.run(fetch())
    assert visited == (["/partner/auth/login"] if flavor == "mm" else []) + list(routes)
    assert api.tournaments(tournaments) == [{"id": "t-1", "name": "Demo Tour"}]
    assert api.events(events) == [{"id": "e-1", "name": "Player A vs Player B"}]
    assert api.markets_by_event(markets) == {"e-1": [{"id": "m-1"}]}


def test_kalshi_uses_native_series_cursor_and_fee_schedule():
    feed = load("kalshi")
    cursors = []

    def handler(request):
        if request.url.path == "/trade-api/v2/series/KXDEMO":
            return httpx.Response(200, json=feed["series"])
        assert request.url.path == "/trade-api/v2/events"
        params = request.url.params
        cursors.append(params.get("cursor"))
        assert dict(params.items()) == {
            "limit": "1",
            "status": "open",
            "series_ticker": "KXDEMO",
            "with_nested_markets": "true",
            **({"cursor": "next-page"} if cursors[-1] else {}),
        }
        return httpx.Response(200, json=feed["last" if cursors[-1] else "first"])

    async def fetch():
        async with client_for(handler) as client:
            series = await kalshi.series_metadata(client, "KXDEMO")
            return series, [page async for page in kalshi.event_pages(client, "KXDEMO", page_limit=1)]

    series, pages = asyncio.run(fetch())
    assert cursors == [None, "next-page"]
    assert series == feed["series"]
    assert pages == [feed["first"]["events"], feed["last"]["events"]]


@pytest.mark.parametrize("yes,price,ask", [(True, "0.4260", "0.4260"), (False, "0.4140", "0.5860")])
def test_kalshi_evidence_retains_native_yes_book_prices_and_rules(yes, price, ask):
    feed = load("kalshi")
    event = feed["first"]["events"][0]
    quote = evidence.kalshi_evidence(
        event,
        event["markets"][0],
        {
            "fee_metadata": feed["series"],
            "event_observed_at": {"KXDEMO-E1": OBSERVED_AT},
        },
        yes=yes,
    )
    assert quote["identity"] == {
        "event_id": "KXDEMO-E1",
        "market_id": "KXDEMO-E1-A",
        "outcome_id": "yes" if yes else "no",
        "native_side": "yes" if yes else "no",
        "series_id": "KXDEMO",
        "source": "kalshi.events.markets",
    }
    native = quote["native_quote"]
    assert (native["native_price"], native["selected_side_ask"], native["native_quantity"]) == (price, ask, None)
    assert native["observed_at"] == "2026-10-02T20:32:00+00:00"
    assert native["provider_updated_at"] == "2026-10-02T20:30:00+00:00"
    assert quote["fee"]["coefficient"] == "0.105"
    assert quote["fee"]["rounding_micros"] == "100"
    settlement = quote["settlement"]
    assert settlement["rules"] == "If the event is canceled, the market is void.\nOvertime counts."
    assert settlement["rules_sha256"] == hashlib.sha256(settlement["rules"].encode()).hexdigest()
    assert settlement["settlement_verified"] is False
    assert settlement["treatments"]["overtime"]["value"] == "Overtime counts."
    assert settlement["treatments"]["push"]["value"] is None


def test_novig_catalog_book_and_nbx_http_fixtures():
    feed = load("novig")
    requests = []

    def handler(request):
        requests.append(request)
        path = request.url.path
        if "/public/catalog/" in path:
            assert request.headers["User-Agent"] == "fixture-catalog"
        if path.endswith("/events"):
            body = feed["last" if request.url.params.get("after") else "first"]
        elif path.endswith("/markets"):
            body = feed["markets"]
        elif path.endswith("/markets/m-1/book"):
            assert request.url.params["depth"] == "1"
            body = feed["book"]
        elif path.endswith("/emm-token"):
            assert json.loads(request.content) == {
                "grant_type": "client_credentials",
                "client_id": "fixture-client",
                "client_secret": "fixture-secret",
            }
            body = feed["token"]
        else:
            assert path.endswith("/markets/open")
            assert request.headers["Authorization"] == "Bearer fixture-nbx-token"
            body = feed["nbx"]
        return httpx.Response(200, json=body)

    async def fetch():
        async with client_for(handler) as client:
            api = novig.NovigClient(
                client, public_headers={"Accept": "application/json", "User-Agent": "fixture-catalog"}
            )
            events = await api.catalog_pages(f"{novig.CATALOG_ROOT}/events", {"league": "PGA"})
            markets = await api.catalog_pages(f"{novig.CATALOG_ROOT}/markets", {"league": "PGA"})
            book = await api.book("m-1")
            token = await api.access_token(("fixture-client", "fixture-secret"))
            rows = await api.nbx_rows(novig.OPEN_MARKETS_URL, {"Authorization": f"Bearer {token}"}, {"league": "PGA"})
            return events, markets, book, rows

    assert asyncio.run(fetch()) == ([feed["first"], feed["last"]], [feed["markets"]], feed["book"], feed["nbx"]["data"])
    assert [request.method for request in requests] == ["GET", "GET", "GET", "GET", "POST", "GET"]
    assert requests[1].url.params["after"] == "cursor-2"
    assert all(
        request.url.params["league"] == "PGA" for request in (requests[0], requests[1], requests[2], requests[5])
    )


def test_novig_evidence_complements_the_opposite_bid_and_counts_only_best_level():
    feed = load("novig")
    event, market = feed["first"]["items"][0], feed["markets"]["items"][0]
    quote = evidence.novig_evidence(
        event,
        market,
        market["outcomes"][0],
        feed["book"],
        observed_at=OBSERVED_AT,
        source="novig.catalog",
    )
    native = quote["native_quote"]
    assert (native["native_price"], native["selected_side_ask"], native["native_quantity"]) == ("0.475", "0.475", "325")
    assert (native["sequence"], native["quantity_unit"]) == (18, "one_cent_contracts")
    assert (quote["fee"]["coefficient"], quote["fee"]["listed_coefficient"]) == ("0", "0.04")
    assert quote["fee"]["rounding_micros"] == "10"
    assert quote["settlement"]["treatments"]["void"] == {
        "value": "FMV",
        "source": "novig.catalog.voids",
        "reason": None,
    }


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ([], "non-object response"),
        ({}, "missing items"),
        ({"items": [], "next": "still-more"}, "refusing truncated data"),
    ],
)
def test_novig_catalog_rejects_malformed_or_partial_pages(body, message):
    async def fetch():
        async with client_for(lambda request: httpx.Response(200, json=body)) as client:
            return await novig.NovigClient(client).catalog_pages(f"{novig.CATALOG_ROOT}/events", {}, max_pages=1)

    with pytest.raises(RuntimeError, match=message):
        asyncio.run(fetch())


@pytest.mark.parametrize(
    ("statuses", "retry_after", "delays", "result"),
    [
        ([429, 200], "3", [3], "book"),
        ([429, 429], "99", [8], "missing"),
        ([429, 429], "NaN", [1], "missing"),
        ([404], None, [], "missing"),
        ([503], None, [], "status_error"),
        (["timeout"], None, [], "transport_error"),
        ([200], None, [], "shape_error"),
    ],
)
def test_novig_book_retry_budget_and_errors(monkeypatch, statuses, retry_after, delays, result):
    feed = load("novig")
    pending = iter(statuses)
    steps = []

    async def sleep(delay):
        steps.append(("sleep", delay))

    async def pace():
        steps.append(("pace", None))

    def handler(request):
        status = next(pending)
        steps.append(("request", status))
        if status == "timeout":
            raise httpx.ReadTimeout("fixture timeout", request=request)
        headers = {"Retry-After": retry_after} if retry_after is not None else {}
        body = feed["book"] if result == "book" and status == 200 else [] if status == 200 else feed["throttled"]
        return httpx.Response(status, headers=headers, json=body)

    async def fetch():
        async with client_for(handler) as client:
            return await novig.NovigClient(client).book("m-1", attempts=2, before_attempt=pace)

    monkeypatch.setattr(transport.asyncio, "sleep", sleep)
    errors = {"status_error": httpx.HTTPStatusError, "transport_error": httpx.ReadTimeout, "shape_error": RuntimeError}
    if result in errors:
        with pytest.raises(errors[result]):
            asyncio.run(fetch())
    else:
        assert asyncio.run(fetch()) == (feed["book"] if result == "book" else None)
    assert steps == [
        step
        for i, status in enumerate(statuses)
        for step in ([("sleep", delays[i - 1])] if i else []) + [("pace", None), ("request", status)]
    ]


@pytest.mark.parametrize(
    ("method", "status", "error"),
    [
        ("login", 401, "rejected NOVIG_CLIENT_ID"),
        ("login", 200, "did not contain an access token"),
        ("rows", 401, "HTTP 401"),
        ("rows", 403, "HTTP 403"),
    ],
)
def test_novig_nbx_rejection_is_fatal_without_retry(method, status, error):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(status, json=load("novig")["rejected"])

    async def fetch():
        async with client_for(handler) as client:
            api = novig.NovigClient(client)
            if method == "login":
                await api.access_token(("fixture-client", "fixture-secret"))
            else:
                await api.nbx_rows(novig.OPEN_MARKETS_URL, {}, {})

    with pytest.raises(novig.NovigCatalogRejected, match=error) as exc:
        asyncio.run(fetch())
    assert isinstance(exc.value, transport.FatalScrapeError)
    assert len(requests) == 1


def test_polymarket_pagination_captures_page_bytes_and_loads_the_document():
    feed = load("polymarket_us")
    captured = []

    def handler(request):
        if request.url.path == "/v2/sports/golf/events":
            assert request.url.params["limit"] == "1"
            body = feed[{"0": "first", "1": "last"}[request.url.params["offset"]]]
        else:
            assert request.url.path == "/v1/events/slug/demo-tour-2026"
            body = feed["detail"]
        return httpx.Response(200, json=body)

    async def fetch():
        async with client_for(handler) as client:
            pages = [
                page
                async for page in polymarket_us.event_pages(
                    client,
                    f"{polymarket_us.BASE_URL}/v2/sports/golf/events",
                    page_size=1,
                    capture=lambda i, response: captured.append((i, response.content)),
                )
            ]
            detail = await polymarket_us.event_document(client, pages[0][0]["slug"])
            return pages, detail.json()

    pages, detail = asyncio.run(fetch())
    assert pages == [feed["first"]["events"], []]
    assert [i for i, _ in captured] == [0, 1]
    assert [json.loads(raw) for _, raw in captured] == [feed["first"], feed["last"]]
    assert detail == feed["detail"]


@pytest.mark.parametrize("index,price,ask", [(0, "0.430", "0.430"), (1, "0.410", "0.590")])
def test_polymarket_evidence_uses_usd_bbo_and_does_not_infer_size(index, price, ask):
    event = load("polymarket_us")["detail"]["event"]
    market = event["markets"][0]
    quote = evidence.polymarket_evidence(event, market, market["marketSides"][index], OBSERVED_AT)
    assert quote["identity"]["outcome_id"] == f"t-{index + 1}"
    native = quote["native_quote"]
    assert (native["native_price"], native["selected_side_ask"], native["native_quantity"]) == (price, ask, None)
    assert quote["fee"]["coefficient"] == "0.0695"
    assert quote["fee"]["rounding_micros"] == "10000"
    assert quote["settlement"]["treatments"]["postponement"]["value"] == market["description"]
    market["bestBidQuote"]["currency"] = "EUR"
    short = evidence.polymarket_evidence(event, market, market["marketSides"][1], OBSERVED_AT)
    assert short["native_quote"]["native_price"] is None


def test_request_pacer_rechecks_a_shared_cooldown_during_sleep():
    now = 100.0
    sleeps = []

    async def sleep(seconds):
        nonlocal now
        sleeps.append(seconds)
        now += seconds
        if len(sleeps) == 1:
            pacer.defer(5)

    pacer = transport.RequestPacer(clock=lambda: now, sleep=sleep)

    async def go():
        await asyncio.gather(*(pacer.wait(2) for _ in range(3)))
        pacer.defer(1)  # an existing two-second spacing still wins
        await pacer.wait(2)

    asyncio.run(go())
    assert sleeps == [2, 5, 2, 2]


def test_kalshi_fee_and_debit_round_up_at_distinct_precisions():
    p, rate = Decimal(".426"), Decimal(".105")
    assert fees.kalshi_trade_fee(p, Decimal(1), rate) == Decimal(".025676")
    assert fees.kalshi_round_debit(p + Decimal(".025676")) == Decimal(".4517")
    assert fees.kalshi_effective_price(0.426, 0.105) == 0.4517
    assert fees.kalshi_effective_price(0.426, 0.105, count=3) == float(Decimal("1.3551") / 3)
    assert fees.kalshi_trade_fee(p, Decimal(".5"), rate) == Decimal(".012838")


@pytest.mark.parametrize(
    ("price", "rate", "count"), [(0, 0.07, 1), (1, 0.07, 1), (0.5, -0.01, 1), (0.5, 0.71, 1), (0.5, 0.07, 0)]
)
def test_kalshi_rejects_invalid_execution_inputs(price, rate, count):
    with pytest.raises(ValueError, match="invalid taker fee input"):
        fees.kalshi_effective_price(price, rate, count)


@pytest.mark.parametrize(("rate", "expected"), [(".0019999", ".00000"), (".002", ".00001"), (".006", ".00002")])
def test_novig_rounds_half_up_in_usd_for_one_cent_contracts(rate, expected):
    assert fees.novig_fill_fee(Decimal(".5"), 1, Decimal(rate)) == Decimal(expected)


@pytest.mark.parametrize(("rate", "expected"), [(".02", ".00"), (".06", ".02"), (".10", ".02")])
def test_polymarket_rounds_aggregate_ties_to_even(rate, expected):
    assert fees.polymarket_fill_fee(Decimal(".5"), 1, Decimal(rate)) == Decimal(expected)


def test_polymarket_unrounded_entry_cost_is_separate_from_fill_fee():
    assert fees.polymarket_taker_cost(0.5, 0.02) == 0.505
    assert fees.polymarket_taker_cost(0.5, 1) == 0.75
    assert fees.polymarket_taker_cost(0.5, float("nan")) is None
    assert fees.polymarket_taker_cost(0, 0.02) is None
