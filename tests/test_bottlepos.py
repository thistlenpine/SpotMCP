"""BottlePOS backend: client behaviour and the MCP tools, against a fake admin API.

Record shapes in FakeBottlePOS were copied from the live spotspirits.bottlepos.com admin API (Dec 2026).
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import hashlib
import json
from collections.abc import AsyncIterator, Callable
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from spotmcp.bottlepos import (
    BottlePOSClient,
    BottlePOSError,
    aggregate_item_sales,
    item_edit_payload,
    price_margin_markup,
    sales_window,
)
from spotmcp.config import Settings
from tests.conftest import FakeIdP, FakeUpstream, Harness, HarnessContext, call_tool, rpc

POS = "https://pos.example.com"


def item(
    item_id: int, code: str, name: str, *, price: str, cost: str, stock: list[tuple[int, str, str]]
) -> dict:
    return {
        "code_id": str(item_id),
        "id": item_id,
        "name": name,
        "code": code,
        "upcfull": "5" + code,
        "price": price,
        "cost": cost,
        "webprice": "0.000",
        "margin": "100.00",
        "markup": "0.00",
        "qty": "1",
        "categoryid": "84",
        "category_name": "BEER",
        "supplierid": "7",
        "supplier_name": "K&Z",
        "showtoweb": True,
        "allowebt": False,
        "showhideinventory": False,
        "itemtags": [],
        "modifiers": [],
        "sort_index": item_id,
        "total_stock": sum(float(s[2]) for s in stock),
        "stock_codes": [
            {"id": str(i), "code": c, "upcfull": "5" + c, "stocklevel": lvl} for i, c, lvl in stock
        ],
    }


class FakeBottlePOS:
    PASSWORD = "s3cret"

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.logins = 0
        self.session_valid = False
        self.expire_next = False
        self.fail: dict[str, tuple[int, Any]] = {}
        self.slow: dict[str, float] = {}
        self.stock_history_fails = False
        self.items = {
            3107: item(3107, "0025446068", "ZIPLINE LEMON MERINGUE SHAKE", price="13.99", cost="0.000",
                       stock=[(3107, "0025446068", "0.00")]),
            18: item(18, "1100010406", "PYRAMID BLUE 100", price="6.99", cost="5.550",
                     stock=[(18, "1100010406", "80.00")]),
            19: item(19, "1100010407", "PYRAMID TWIN", price="9.99", cost="0.000",
                     stock=[(19, "1100010407", "4.00"), (91, "1100010499", "2.00")]),
            20: item(20, "2200", "DUPE A", price="1.00", cost="0.50", stock=[(20, "2200", "1.00")]),
            21: item(21, "2200", "DUPE B", price="1.00", cost="0.50", stock=[(21, "2200", "1.00")]),
        }  # fmt: skip
        self.promotions: dict[str, dict[str, Any]] = {
            "2": {
                "name": "20% Off Tobacco",
                "type": "Item",
                "sdate": "",
                "edate": "",
                "promotionType": "percent",
                "promotionStatus": 1,
                "couponstatus": False,
                "couponcode": "0",
                "catModifiersIds": [],
                "modifiers": [{"qty": "1", "price": "20", "type": "percent", "status": 1}],
                "modifiersIds": ["18", "19"],
                "id": "2",
            },
            "1": {
                "name": "Planters 2/1.09",
                "type": "Item",
                "sdate": "02/08/2026",
                "edate": "02/01/2029",
                "promotionType": "simple",
                "promotionStatus": 0,
                "couponstatus": False,
                "couponcode": "0",
                "catModifiersIds": ["84"],
                "modifiers": [{"qty": "2", "price": "1.09", "type": "simple", "status": 1}],
                "modifiersIds": ["506"],
                "id": "1",
            },
        }
        self.next_promo_id = 16
        self.sales_rows = [
            {"name": "JACK LINKS BEEF STICK", "itemstockcode": "1708289041", "categoryname": "SNACKS",
             "suppliername": "COSTCO", "item_cost": "0.60", "soldqty": 3, "netqty": 3, "soldtotal": "3.60",
             "refundtotal": "0.00", "refundqty": "0.00", "discounttotal": "0.00", "nettaxtotal": "0.25",
             "stocklevel": "-44.00", "customerid": None},
            {"name": "JACK LINKS BEEF STICK", "itemstockcode": "1708289041", "categoryname": "SNACKS",
             "suppliername": "COSTCO", "item_cost": "0.60", "soldqty": 2, "netqty": 1, "soldtotal": "2.40",
             "refundtotal": "1.20", "refundqty": "1.00", "discounttotal": "0.40", "nettaxtotal": "0.08",
             "stocklevel": "-44.00", "customerid": "12"},
            {"name": "PYRAMID BLUE 100", "itemstockcode": "1100010406", "categoryname": "TOBACCO",
             "suppliername": "WILDHORSE", "item_cost": "5.55", "soldqty": 2, "netqty": 2,
             "soldtotal": "13.98", "refundtotal": "0.00", "refundqty": "0.00", "discounttotal": "0.00",
             "nettaxtotal": "1.00", "stocklevel": "78.00", "customerid": None},
            {"name": "", "itemstockcode": "", "soldtotal": "9.99"},
        ]  # fmt: skip
        self.app = Starlette(routes=[Route("/api/{action:path}", self.handle, methods=["POST"])])

    def find(self, code: str) -> list[dict[str, Any]]:
        return [
            i
            for i in self.items.values()
            if code in i["code"] or any(code in sc["code"] for sc in i["stock_codes"])
        ]

    async def handle(self, request: Request) -> Response:
        action = request.path_params["action"]
        form = await request.form()
        raw = form.get("data")
        payload = json.loads(str(raw)) if raw is not None else None
        self.calls.append((action, payload))
        if action in self.slow:
            await asyncio.sleep(self.slow[action])
        if action == "auth":
            if payload["password"] != hashlib.sha256(self.PASSWORD.encode()).hexdigest():
                return JSONResponse({"errorCode": "auth", "error": "Access Denied", "data": ""})
            self.logins += 1
            self.session_valid = True
            return JSONResponse({"errorCode": "OK", "error": "OK", "data": {"username": "admin"}})
        if self.expire_next:
            self.expire_next = False
            self.session_valid = False
        if not self.session_valid:
            return PlainTextResponse("<html>sign in</html>")
        if action in self.fail:
            status, body = self.fail[action]
            return JSONResponse(body, status_code=status)
        handler = getattr(self, "do_" + action.replace("/", "_"), None)
        if handler is None:
            return JSONResponse({"errorCode": "request", "error": "No such action", "data": ""})
        result: Response = handler(payload)
        return result

    @staticmethod
    def ok(data: Any, error: str = "OK") -> JSONResponse:
        return JSONResponse({"errorCode": "OK", "error": error, "data": data})

    def do_items_search(self, p: dict[str, Any]) -> Response:
        if not p.get("advancesearch"):
            return self.ok({})
        found = list(self.items.values())
        if p["code"]:
            found = self.find(p["code"])
        if p["name"]:
            found = [i for i in found if p["name"].lower() in i["name"].lower()]
        if p["price"]["from"]:
            found = [i for i in found if float(i["price"]) >= float(p["price"]["from"])]
        if p["price"]["to"]:
            found = [i for i in found if float(i["price"]) <= float(p["price"]["to"])]
        return self.ok({str(i["id"]): copy.deepcopy(i) for i in found})

    def do_items_edit(self, p: dict[str, Any]) -> Response:
        current = self.items[int(p["id"])]
        for key in ("price", "webprice", "margin", "markup"):
            current[key] = p[key]
        return self.ok(copy.deepcopy(current))

    def do_stock_set(self, p: dict[str, Any]) -> Response:
        current = self.items[int(p["storeditemid"])]
        for sc in current["stock_codes"]:
            if sc["id"] == p["stock_code_id"]:
                sc["stocklevel"] = p["amount"]
        return self.ok("", "Could not create stock history record" if self.stock_history_fails else "OK")

    def do_stock_promotions_get(self, p: dict[str, Any]) -> Response:
        return self.ok(copy.deepcopy(self.promotions))

    def do_stock_promotions_set(self, p: dict[str, Any]) -> Response:
        promo_id = str(self.next_promo_id)
        self.next_promo_id += 1
        self.promotions[promo_id] = {**p, "id": promo_id}
        return self.ok(True)

    def do_stock_promotions_delete(self, p: dict[str, Any]) -> Response:
        self.promotions.pop(str(p["id"]), None)
        return self.ok(True)

    def do_stats_itemselling(self, p: dict[str, Any]) -> Response:
        return self.ok({str(i): r for i, r in enumerate(self.sales_rows)})


@pytest.fixture
def pos() -> FakeBottlePOS:
    return FakeBottlePOS()


@pytest.fixture
def pos_settings(make_settings: Callable[..., Settings]) -> Callable[..., Settings]:
    def factory(**overrides: Any) -> Settings:
        values: dict[str, Any] = {
            "upstream_base_url": None,
            "allow_any_query": False,
            "bottlepos_url": POS,
            "bottlepos_username": "admin",
            "bottlepos_password": FakeBottlePOS.PASSWORD,
        }
        values.update(overrides)
        return make_settings(**values)

    return factory


def pos_http(fake: FakeBottlePOS) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=fake.app), base_url=POS)


@pytest.fixture
async def ph(
    pos_settings: Callable[..., Settings], idp: FakeIdP, upstream: FakeUpstream, pos: FakeBottlePOS
) -> AsyncIterator[Harness]:
    async with pos_http(pos) as http, HarnessContext(pos_settings(), idp, upstream, bottlepos_http=http) as h:
        yield h


def ok(result: dict[str, Any]) -> dict[str, Any]:
    assert not result.get("isError"), result
    content: dict[str, Any] = result["structuredContent"]
    return content


def err(result: dict[str, Any]) -> str:
    assert result["isError"] is True, result
    return str(result["content"][0]["text"])


# --- configuration and registration ---------------------------------------------------------------------


def test_requires_a_backend(make_settings: Callable[..., Settings]) -> None:
    with pytest.raises(ValueError, match="at least one backend"):
        make_settings(upstream_base_url=None)


def test_bottlepos_requires_credentials(make_settings: Callable[..., Settings]) -> None:
    with pytest.raises(ValueError, match="USERNAME and SPOTMCP_BOTTLEPOS_PASSWORD"):
        make_settings(bottlepos_url=POS)


def test_bottlepos_url_must_be_https(pos_settings: Callable[..., Settings]) -> None:
    with pytest.raises(ValueError, match="bottlepos_url must use https"):
        pos_settings(bottlepos_url="http://pos.example.com")


async def test_tool_list_bottlepos_only(ph: Harness) -> None:
    tools = {t["name"]: t for t in (await rpc(ph, "tools/list")).json()["result"]["tools"]}
    assert set(tools) == {
        "search_inventory",
        "get_item",
        "get_sales_report",
        "list_discounts",
        "create_discount",
        "delete_discount",
        "set_inventory_count",
        "set_unit_price",
    }
    assert tools["get_sales_report"]["annotations"]["readOnlyHint"] is True
    assert tools["set_unit_price"]["annotations"]["readOnlyHint"] is False
    assert tools["delete_discount"]["annotations"]["destructiveHint"] is True


async def test_write_tools_can_be_switched_off(
    pos_settings: Callable[..., Settings], idp: FakeIdP, upstream: FakeUpstream, pos: FakeBottlePOS
) -> None:
    settings = pos_settings(bottlepos_write_tools=False)
    async with pos_http(pos) as http, HarnessContext(settings, idp, upstream, bottlepos_http=http) as h:
        names = {t["name"] for t in (await rpc(h, "tools/list")).json()["result"]["tools"]}
    assert names == {"search_inventory", "get_item", "get_sales_report", "list_discounts"}


async def test_both_backends_register_all_tools(
    pos_settings: Callable[..., Settings], idp: FakeIdP, upstream: FakeUpstream, pos: FakeBottlePOS
) -> None:
    settings = pos_settings(upstream_base_url="https://internal.example.com/api", allow_any_query=True)
    async with pos_http(pos) as http, HarnessContext(settings, idp, upstream, bottlepos_http=http) as h:
        init = await rpc(h, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                           "clientInfo": {"name": "t", "version": "0"}})  # fmt: skip
        names = {t["name"] for t in (await rpc(h, "tools/list")).json()["result"]["tools"]}
    assert "run_saved_query" in names and "search_inventory" in names
    text = init.json()["result"]["instructions"]
    assert "BottlePOS" in text and "Saved queries" in text


# --- client ---------------------------------------------------------------------------------------------


async def test_login_once_with_hashed_password_and_form_encoding(
    pos_settings: Callable[..., Settings], pos: FakeBottlePOS
) -> None:
    async with pos_http(pos) as http:
        client = BottlePOSClient(pos_settings(), http=http)
        await client.search_items({"name": "pyramid"})
        await client.list_promotions()
    assert pos.logins == 1
    action, payload = pos.calls[0]
    assert action == "auth"
    assert payload["username"] == "admin"
    assert payload["password"] == hashlib.sha256(b"s3cret").hexdigest()
    assert [c[0] for c in pos.calls[1:]] == ["items/search", "stock/promotions/get"]


async def test_relogin_once_when_session_expires(
    pos_settings: Callable[..., Settings], pos: FakeBottlePOS
) -> None:
    async with pos_http(pos) as http:
        client = BottlePOSClient(pos_settings(), http=http)
        await client.list_promotions()
        pos.expire_next = True
        promos = await client.list_promotions()
    assert pos.logins == 2
    assert {p["id"] for p in promos} == {"1", "2"}


async def test_relogin_on_auth_error_code(pos_settings: Callable[..., Settings], pos: FakeBottlePOS) -> None:
    async with pos_http(pos) as http:
        client = BottlePOSClient(pos_settings(), http=http)
        await client.list_promotions()
        pos.fail["stock/promotions/get"] = (200, {"errorCode": "auth", "error": "Session expired"})
        with pytest.raises(BottlePOSError, match="Session expired"):
            await client.list_promotions()
    assert pos.logins == 2


async def test_bad_password(pos_settings: Callable[..., Settings], pos: FakeBottlePOS) -> None:
    async with pos_http(pos) as http:
        client = BottlePOSClient(pos_settings(bottlepos_password="wrong"), http=http)
        with pytest.raises(BottlePOSError, match="sign-in was rejected"):
            await client.list_promotions()


async def test_persistent_auth_failure(pos_settings: Callable[..., Settings], pos: FakeBottlePOS) -> None:
    pos.fail["stock/promotions/get"] = (403, {})
    async with pos_http(pos) as http:
        client = BottlePOSClient(pos_settings(), http=http)
        with pytest.raises(BottlePOSError, match="HTTP 403"):
            await client.list_promotions()
    assert pos.logins == 2


async def test_http_error_and_bad_shape(pos_settings: Callable[..., Settings], pos: FakeBottlePOS) -> None:
    async with pos_http(pos) as http:
        client = BottlePOSClient(pos_settings(), http=http)
        pos.fail["stock/promotions/get"] = (500, {"error": "boom"})
        with pytest.raises(BottlePOSError, match="HTTP 500"):
            await client.list_promotions()
        pos.fail["stock/promotions/get"] = (200, ["not", "an", "object"])
        with pytest.raises(BottlePOSError, match="unexpected BottlePOS response shape"):
            await client.list_promotions()


async def test_timeout(pos_settings: Callable[..., Settings], pos: FakeBottlePOS) -> None:
    pos.slow["stock/promotions/get"] = 1.0
    async with pos_http(pos) as http:
        client = BottlePOSClient(pos_settings(bottlepos_timeout_seconds=0.1), http=http)
        with pytest.raises(BottlePOSError, match="did not answer"):
            await client.list_promotions()


async def test_transport_error(pos_settings: Callable[..., Settings]) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    async with httpx.AsyncClient(transport=httpx.MockTransport(refuse), base_url=POS) as http:
        client = BottlePOSClient(pos_settings(), http=http)
        with pytest.raises(BottlePOSError, match="ConnectError"):
            await client.list_promotions()


async def test_owned_http_client_is_closed(pos_settings: Callable[..., Settings]) -> None:
    client = BottlePOSClient(pos_settings())
    await client.aclose()
    assert client._http.is_closed


def test_sales_window_is_store_local_days() -> None:
    tz = ZoneInfo("America/Chicago")
    window = sales_window(dt.date(2026, 12, 11), dt.date(2026, 12, 11), tz)
    start = dt.datetime.fromtimestamp(window["stime"] / 1000, tz)
    end = dt.datetime.fromtimestamp((window["etime"] + 1) / 1000, tz)
    assert (start.isoformat(), end.isoformat()) == ("2026-12-11T00:00:00-06:00", "2026-12-12T00:00:00-06:00")
    assert window["timezoneOffset"] == 360
    summer = sales_window(dt.date(2026, 7, 1), dt.date(2026, 7, 31), tz)
    assert summer["timezoneOffset"] == 300


def test_margin_markup_matches_stored_values() -> None:
    assert price_margin_markup(Decimal("6.99"), Decimal("5.55")) == ("20.60", "25.95")
    assert price_margin_markup(Decimal("8.99"), Decimal("5.60")) == ("37.71", "60.54")
    assert price_margin_markup(Decimal("13.99"), Decimal("0")) == ("100.00", "0.00")


def test_item_edit_payload_shape() -> None:
    record = item(18, "1100010406", "PYRAMID", price="6.99", cost="5.55", stock=[(18, "1100010406", "80.00")])
    payload = item_edit_payload(record)
    assert payload["id"] == "18"
    assert payload["showtoweb"] == 1 and payload["allowebt"] == 0
    assert "category_name" not in payload and "total_stock" not in payload
    assert payload["stock_codes"] == [
        {"id": "18", "code": "1100010406", "stocklevel": "80.00", "upcfull": "51100010406"}
    ]


def test_aggregate_item_sales_matches_skill_columns() -> None:
    rows = FakeBottlePOS().sales_rows
    out = aggregate_item_sales(rows, days=2)
    jack = next(r for r in out if r["stock_code"] == "1708289041")
    assert jack["total_units_sold"] == 4
    assert jack["total_revenue"] == 4.80  # 3.60 + 2.40 - 1.20 refunded
    assert jack["total_cost"] == 2.40
    assert jack["total_profit"] == 2.40
    assert jack["profit_margin_pct"] == 50.0
    assert jack["avg_daily_units_sold"] == 2.0
    assert jack["avg_price"] == 1.2
    assert jack["total_discounts"] == 0.40
    assert jack["refunds"] == 1.20 and jack["gross_units_sold"] == 5
    assert out[0]["item_name"] == "PYRAMID BLUE 100"  # sorted by revenue
    assert len(out) == 2  # the nameless row is skipped
    assert aggregate_item_sales([{"name": "X", "netqty": "bad"}], days=1)[0]["avg_price"] == 0.0


# --- read tools -----------------------------------------------------------------------------------------


async def test_search_inventory(ph: Harness, pos: FakeBottlePOS) -> None:
    content = ok(await call_tool(ph, "search_inventory", {"name": "pyramid", "price_min": 5, "limit": 1}))
    assert content["total_matched"] == 2 and content["truncated"] is True
    first = content["items"][0]
    assert first["name"] == "PYRAMID BLUE 100"
    assert first["qty_on_hand"] == 80.0
    assert first["stock_codes"][0]["stock_code_id"] == "18"
    sent = next(p for a, p in pos.calls if a == "items/search")
    assert sent["price"] == {"from": "5", "to": ""} and sent["advancesearch"] is True


async def test_search_inventory_needs_a_filter(ph: Harness) -> None:
    assert "at least one filter" in err(await call_tool(ph, "search_inventory", {}))
    assert ok(await call_tool(ph, "search_inventory", {"closeout_only": True}))["total_matched"] == 5


async def test_get_item(ph: Harness) -> None:
    content = ok(await call_tool(ph, "get_item", {"code": "0025446068"}))
    assert content["item"]["name"] == "ZIPLINE LEMON MERINGUE SHAKE"
    assert "matches 2 items" in err(await call_tool(ph, "get_item", {"code": "2200"}))
    assert ok(await call_tool(ph, "get_item", {"code": "2200", "item_id": "21"}))["item"]["name"] == "DUPE B"
    assert "no item found" in err(await call_tool(ph, "get_item", {"code": "999"}))


async def test_get_sales_report(ph: Harness, pos: FakeBottlePOS) -> None:
    content = ok(
        await call_tool(ph, "get_sales_report", {"start_date": "2026-12-10", "end_date": "2026-12-11"})
    )
    assert content["days"] == 2 and content["item_count"] == 2
    assert content["totals"]["total_revenue"] == 18.78
    assert content["totals"]["total_units_sold"] == 6
    sent = next(p for a, p in pos.calls if a == "stats/itemselling")
    assert sent["supplierid"] == "0" and sent["timezoneOffset"] == 360
    snacks = ok(
        await call_tool(
            ph,
            "get_sales_report",
            {"start_date": "2026-12-10", "end_date": "2026-12-11", "category": "snacks", "limit": 1},
        )
    )
    assert [i["item_name"] for i in snacks["items"]] == ["JACK LINKS BEEF STICK"]
    by_supplier = ok(
        await call_tool(
            ph,
            "get_sales_report",
            {"start_date": "2026-12-10", "end_date": "2026-12-10", "supplier": "Nobody"},
        )
    )
    assert by_supplier["item_count"] == 0 and by_supplier["totals"]["profit_margin_pct"] == 0.0


async def test_get_sales_report_window_limits(ph: Harness) -> None:
    backwards = {"start_date": "2026-12-10", "end_date": "2026-12-01"}
    assert "on or after" in err(await call_tool(ph, "get_sales_report", backwards))
    too_long = {"start_date": "2026-01-01", "end_date": "2026-12-01"}
    assert "maximum is 92" in err(await call_tool(ph, "get_sales_report", too_long))


async def test_list_discounts(ph: Harness) -> None:
    content = ok(await call_tool(ph, "list_discounts"))
    by_id = {d["id"]: d for d in content["discounts"]}
    assert by_id["1"]["kind"] == "multibuy" and by_id["1"]["category_ids"] == ["84"]
    assert by_id["2"]["tiers"] == [{"quantity": "1", "value": "20", "type": "percent", "active": True}]
    active = ok(await call_tool(ph, "list_discounts", {"active_only": True, "name_contains": "tobacco"}))
    assert [d["id"] for d in active["discounts"]] == ["2"]


async def test_backend_error_becomes_tool_error(ph: Harness, pos: FakeBottlePOS) -> None:
    pos.fail["stock/promotions/get"] = (200, {"errorCode": "db", "error": "Database unavailable"})
    assert "Database unavailable" in err(await call_tool(ph, "list_discounts"))


# --- write tools ----------------------------------------------------------------------------------------


async def test_create_discount(ph: Harness, pos: FakeBottlePOS) -> None:
    args = {
        "name": "Weekend 2 for 9",
        "kind": "multibuy",
        "value": 9,
        "quantity": 2,
        "start_date": "2026-12-12",
        "end_date": "2026-12-14",
        "item_ids": ["18", 19],
    }
    content = ok(await call_tool(ph, "create_discount", args))
    assert content["discount"]["id"] == "16"
    sent = next(p for a, p in pos.calls if a == "stock/promotions/set")
    assert sent["promotionType"] == "simple" and sent["promotionStatus"] == 1
    assert sent["sdate"] == "12/12/2026" and sent["edate"] == "12/14/2026"
    assert sent["modifiersIds"] == ["18", "19"]
    tier = sent["modifiers"][0]
    assert (tier["qty"], tier["price"], tier["type"], tier["name"]) == ("2", "9", "simple", "2 for 9")
    assert "already exists" in err(await call_tool(ph, "create_discount", args))


async def test_create_discount_validation(ph: Harness, pos: FakeBottlePOS) -> None:
    base = {"name": "X", "kind": "percent", "start_date": "2026-12-12", "end_date": "2026-12-14"}
    assert "over 100" in err(await call_tool(ph, "create_discount", {**base, "value": 150}))
    backwards = {**base, "value": 10, "end_date": "2026-12-01"}
    assert "on or after" in err(await call_tool(ph, "create_discount", backwards))
    pos.do_stock_promotions_set = lambda p: FakeBottlePOS.ok(True)  # type: ignore[method-assign]
    assert "does not appear" in err(await call_tool(ph, "create_discount", {**base, "value": 10}))


async def test_delete_discount(ph: Harness, pos: FakeBottlePOS) -> None:
    content = ok(await call_tool(ph, "delete_discount", {"discount_id": "1"}))
    assert content["deleted"] is True and content["discount"]["name"] == "Planters 2/1.09"
    assert "1" not in pos.promotions
    assert "not found" in err(await call_tool(ph, "delete_discount", {"discount_id": "1"}))
    pos.do_stock_promotions_delete = lambda p: FakeBottlePOS.ok(True)  # type: ignore[method-assign]
    assert "still listed" in err(await call_tool(ph, "delete_discount", {"discount_id": "2"}))


async def test_set_inventory_count(ph: Harness, pos: FakeBottlePOS) -> None:
    pos.stock_history_fails = True
    content = ok(await call_tool(ph, "set_inventory_count", {"code": "1100010406", "quantity": 72}))
    assert content["before"] == 80.0 and content["after"] == 72.0 and content["verified"] is True
    assert content["warning"] == "Could not create stock history record"
    sent = next(p for a, p in pos.calls if a == "stock/set")
    assert sent == {"storeditemid": "18", "locationid": "1", "amount": "72.00", "stock_code_id": "18"}


async def test_set_inventory_count_multiple_stock_codes(ph: Harness, pos: FakeBottlePOS) -> None:
    assert "pass stock_code_id" in err(
        await call_tool(ph, "set_inventory_count", {"code": "1100010407", "quantity": 1})
    )
    content = ok(
        await call_tool(
            ph, "set_inventory_count", {"code": "1100010407", "quantity": 5, "stock_code_id": "91"}
        )
    )
    assert content["after"] == 5.0 and pos.items[19]["stock_codes"][0]["stocklevel"] == "4.00"
    missing = {"code": "1100010407", "quantity": 5, "stock_code_id": "404"}
    assert "no matching stock code" in err(await call_tool(ph, "set_inventory_count", missing))


async def test_set_unit_price(ph: Harness, pos: FakeBottlePOS) -> None:
    content = ok(await call_tool(ph, "set_unit_price", {"code": "1100010406", "price": 7.49}))
    assert content["before"]["price"] == "6.99"
    assert content["after"] == {"price": "7.49", "webprice": "0.000", "margin": "25.90", "markup": "34.95"}
    assert content["verified"] is True
    edit = next(p for a, p in pos.calls if a == "items/edit")
    assert edit["id"] == "18" and edit["name"] == "PYRAMID BLUE 100" and edit["showtoweb"] == 1
    web = ok(
        await call_tool(ph, "set_unit_price", {"code": "0025446068", "price": 12.5, "also_web_price": True})
    )
    assert web["after"]["webprice"] == "12.50" and web["after"]["margin"] == "100.00"


async def test_set_unit_price_unverified(ph: Harness, pos: FakeBottlePOS) -> None:
    pos.do_items_edit = lambda p: FakeBottlePOS.ok({})  # type: ignore[method-assign]
    content = ok(await call_tool(ph, "set_unit_price", {"code": "1100010406", "price": 7.49}))
    assert content["verified"] is False and content["after"]["price"] == "6.99"
