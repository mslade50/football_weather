import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from pipeline.model.fair import consensus, vigfree_prob
from pipeline.model.total_prices import compare_totals
from pipeline.odds.kalshi import KalshiScraper
from pipeline.odds.parsers import novig, prophetx


def catalog():
    return json.loads((Path(__file__).parent / "fixtures/raw/novig/catalog_nfl.json").read_text())


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("signed_zero", ["0", "+0", "-0"])
def test_novig_pickem_uses_team_identity(reverse, signed_zero):
    payload = catalog()
    spread = payload["markets"][0]["items"][0]
    spread["strike"] = signed_zero
    spread["description"] = f"DET {signed_zero}"
    spread["outcomes"][0]["name"] = f"GB {signed_zero}"
    spread["outcomes"][1]["name"] = "DET -0"
    if reverse:
        spread["outcomes"].reverse()
    payload["books"]["spread-main"]["orders"]["h1"][0]["price"] = ".6"
    markets = {m["id"]: m for m in novig.catalog_events(payload)[0]["markets"]}
    assert {o["id"]: (o["type"], o["available"]) for o in markets["spread-main"]["outcomes"]} == {
        "a1": ("Away", .4), "h1": ("Home", .5)}
    assert {o["id"]: o["type"] for o in markets["ml"]["outcomes"]} == {"a3": "Away", "h3": "Home"}
    quotes = [r for r in novig.parse(payload, "nfl") if r.source_id == "e-lions:spread-main"]
    assert all(r.outcome_ids == {"away": "a1", "home": "h1"} for r in quotes)


@pytest.mark.parametrize("price,ask", [(".635", .365), (.635, .365), (".996", .004), (".004", .996)])
def test_novig_preserves_milliprices(price, ask):
    assert novig.taker_prices(["a", "b"], {"orders": {"b": [{"price": price, "qty": 2}]}}) == {"a": ask}


def test_novig_uses_highest_funded_on_grid_price():
    levels = [{"price": ".65", "qty": 0}, {"price": ".605", "qty": 2}, {"price": ".6", "qty": 100},
              {"price": ".667", "qty": 100}]
    for ordered in (levels, levels[::-1]):
        assert novig.taker_prices(["a", "b"], {"orders": {"b": ordered}}) == {"a": .395}


def test_novig_reference_midpoint_and_one_sided_consensus():
    payload = catalog()
    orders = payload["books"]["total-main"]["orders"]
    orders["o1"][0]["price"] = orders["u1"][0]["price"] = ".45"
    now = datetime(2026, 11, 29, tzinfo=timezone.utc)
    rows = [r for r in novig.parse(payload, "nfl", scraped_at=now) if r.source_id == "e-lions:total-main"]
    assert [r.odds for r in rows] == [-122, -122]
    assert vigfree_prob(*rows) == .5
    orders["o1"][0]["price"] = ".5"
    rows = [r for r in novig.parse(payload, "nfl", scraped_at=now) if r.source_id == "e-lions:total-main"]
    assert vigfree_prob(*rows) + vigfree_prob(*rows[::-1]) == pytest.approx(1)
    del orders["o1"]
    rows = [r for r in novig.parse(payload, "nfl", scraped_at=now) if r.source_id == "e-lions:total-main"]
    assert len(rows) == 1
    assert consensus("nfl", rows, "total", now).prob is None


@pytest.mark.parametrize("odds,net", [(100, 1.98), (-200, 1.49), (135, 2.323)])
def test_prophetx_total_compares_exact_net_return(odds, net):
    now = datetime(2026, 11, 29, tzinfo=timezone.utc)
    event = SimpleNamespace(sport="nfl", game_id="nfl:fixture", event_id="id")
    row = prophetx._make(event, "total", "under", odds, 44.5, True, {"line_id": "123"}, now)
    fair = SimpleNamespace(fair_total=44.5, total=SimpleNamespace(prob=.496, thin=False), edges=[])
    quote, = compare_totals("nfl", [row], fair, now=now)["reference_quotes"]
    assert quote["odds"] == odds
    assert quote["cost_prob"] == pytest.approx(1 / net)
    assert quote["ev_roi"] == pytest.approx(.504 * net - 1)


def test_football_kalshi_collects_short_pages(monkeypatch):
    from pipeline.odds import kalshi

    monkeypatch.setattr(kalshi, "PAGE_LIMIT", 2)

    def reply(request):
        second = request.url.params.get("cursor") == "next"
        return httpx.Response(200, json={"events": [{"event_ticker": "B" if second else "A"}],
                                         "cursor": "" if second else "next"})

    async def collect():
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
            return await KalshiScraper()._fetch_all_events(client, "SERIES")

    assert [e["event_ticker"] for e in asyncio.run(collect())] == ["A", "B"]
