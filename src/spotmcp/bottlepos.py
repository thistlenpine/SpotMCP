"""Async client for the BottlePOS admin site's internal API.

BottlePOS has no public API. These are the calls its own admin pages make, captured from
spotspirits.bottlepos.com in December 2026. Every call is a ``POST /api/<action>`` with a form-encoded body
``data=<json>`` and answers ``{"errorCode": "OK", "error": ..., "data": ...}``. The server ignores JSON
request bodies (an item search sent as JSON silently returns nothing), so the form encoding is required.

Authentication is a cookie session opened by ``POST /api/auth`` with a SHA-256 hashed password. The client
logs in lazily, and if a call is rejected for authentication it logs in again once and retries.
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import hashlib
import json
import logging
import time
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from spotmcp.config import Settings

logger = logging.getLogger(__name__)

AUTH_HINTS = ("auth", "login", "session", "permission", "denied")


class BottlePOSError(Exception):
    """A BottlePOS failure whose message is safe to show to the caller."""


class BottlePOSAuthError(BottlePOSError):
    pass


class BottlePOSTimeoutError(BottlePOSError):
    pass


@dataclass(frozen=True)
class CallResult:
    data: Any
    message: str  # the server's "error" field; "OK" on a clean success


# --- Item search ---------------------------------------------------------------------------------------

_EMPTY_RANGE = {"from": "", "to": ""}

# The admin Items grid's advanced-search payload. Every key must be present or the server ignores the search.
ITEM_SEARCH_TEMPLATE: dict[str, Any] = {
    "code": "",
    "qtyonhand": _EMPTY_RANGE,
    "name": "",
    "price": _EMPTY_RANGE,
    "margin": _EMPTY_RANGE,
    "cost": _EMPTY_RANGE,
    "description": "",
    "vendoritemno": "",
    "taxid": "",
    "categoryid": "",
    "supplierid": "",
    "unitspercase": "",
    "qty": "",
    "alt_name": "",
    "reorder_point": "",
    "reorder_value": "",
    "itemrank": "",
    "itemtype": "",
    "shortcutkeys": False,
    "bulksale": False,
    "autoupdate": False,
    "promptforqty": False,
    "donottrackinventory": False,
    "ebteligible": False,
    "donotdiscount": False,
    "excludefrompromotion": False,
    "donotshowtowebstore": False,
    "promotionid": "",
    "notes": "",
    "reminddate": "",
    "closeout": False,
    "showhideinventory": False,
    "vendorname": "",
    "itemtags": [],
    "tagsopt": "all",
    "additionalcharges": [],
    "additionalopt": "all",
    "itemminprice": "",
    "advancesearch": True,
}

# Fields /api/items/edit accepts, copied from an item search record. Read-only/computed fields returned by
# search (code_id, total_stock, upcfull, category_name, supplier_name, sort_index, ...) are left out.
ITEM_EDIT_FIELDS = (
    "code", "qty", "name", "alt_name", "description", "taxid", "unitspercase", "casecosttotal", "cost",
    "lastcost", "price", "webprice", "margin", "markup", "supplierid", "categoryid", "minprice",
    "reorder_value", "reorder_point", "itemrank", "itemdeposit", "vendoritemno", "autoupdate",
    "promptforqty", "donottrackinventory", "notes", "itemtype", "reminddate", "closeout",
    "donotdiscountitem", "excludefrompromotion", "vendorname", "itemtags", "shortcutkeys", "shortcutname",
    "itemsortno", "color_code", "itemviewonprompt", "additionalcharges", "pointsmultiplier", "pointsvalue",
    "type", "percenttype", "custom_image", "merge_ids", "modifiers", "additionalPrice",
)  # fmt: skip
ITEM_EDIT_INT_FLAGS = ("showtoweb", "showhideinventory", "allowebt")


def item_edit_payload(item: dict[str, Any]) -> dict[str, Any]:
    """Build an /api/items/edit body from a full item record, as the admin item form sends it."""
    payload: dict[str, Any] = {"id": str(item["id"])}
    for key in ITEM_EDIT_FIELDS:
        if key in item:
            payload[key] = item[key]
    for key in ITEM_EDIT_INT_FLAGS:
        payload[key] = 1 if item.get(key) else 0
    payload["stock_codes"] = [
        {k: sc.get(k) for k in ("id", "code", "stocklevel", "upcfull")}
        for sc in item.get("stock_codes") or []
    ]
    return payload


def _money(value: Decimal) -> str:
    return str(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def price_margin_markup(price: Decimal, cost: Decimal) -> tuple[str, str]:
    """Margin and markup as BottlePOS stores them: (price-cost)/price and (price-cost)/cost, in percent.

    Checked against stored items, e.g. price 6.99 / cost 5.55 -> margin 20.60, markup 25.95. An item with
    no cost is stored as margin 100.00 / markup 0.00.
    """
    if cost <= 0:
        return "100.00", "0.00"
    margin = (price - cost) / price * 100 if price else Decimal(0)
    markup = (price - cost) / cost * 100
    return _money(margin), _money(markup)


# --- Promotions (shown as discounts) --------------------------------------------------------------------

PROMOTION_TYPES = {"percent": "percent", "multibuy": "simple"}


def _mmddyyyy(day: dt.date) -> str:
    return day.strftime("%m/%d/%Y")


def build_promotion(
    *,
    name: str,
    kind: str,
    value: Decimal,
    quantity: int,
    start: dt.date,
    end: dt.date,
    item_ids: list[str],
    category_ids: list[str],
    active: bool,
) -> dict[str, Any]:
    """A /api/stock/promotions/set body, with the same fields the admin Manage Promotions form saves."""
    promo_type = PROMOTION_TYPES[kind]
    sdate, edate = _mmddyyyy(start), _mmddyyyy(end)
    value_str = format(value.normalize(), "f")
    status = 1 if active else 0
    return {
        "name": name,
        "type": "Item",
        "sdate": sdate,
        "edate": edate,
        "promotax": "",
        "promotionType": promo_type,
        "promotionStatus": status,
        "scandatapromotion": 0,
        "webstoreenablepromotion": 0,
        "promotionforall": 0,
        "promotionforallitems": 0,
        "allowallcustomers": 0,
        "loyaltycustomersonly": 0,
        "maxloyaltydiscountamount": "",
        "maxredemptionsperday": "",
        "redemptioncapmessage": "",
        "lifetimelimittype": "nolimit",
        "lifetimeredemptionlimit": "",
        "promoappytype": "default",
        "couponstatus": False,
        "couponcode": "0",
        "selweekdays": {},
        "catModifiersIds": list(category_ids),
        "sizeModifiersIds": [],
        "tagsModifiers": [],
        "modifiers": [
            {
                "qty": str(quantity),
                "price": value_str,
                "type": promo_type,
                "status": status,
                "scandatapromotion": 0,
                "sdate": sdate,
                "edate": edate,
                "promotax": "",
                "promotionforallitems": 0,
                "name": f"{quantity} for {value_str}",
            }
        ],
        "modifiersIds": list(item_ids),
        "custModifiersIds": [],
        "custGroupsModifiersIds": [],
    }


def summarize_promotion(promo: dict[str, Any]) -> dict[str, Any]:
    """A compact, stable view of a promotion record."""
    tiers = [
        {
            "quantity": m.get("qty"),
            "value": m.get("price"),
            "type": m.get("type"),
            "active": m.get("status") == 1,
        }
        for m in promo.get("modifiers") or []
    ]
    kind = {"simple": "multibuy"}.get(promo.get("promotionType", ""), promo.get("promotionType"))
    return {
        "id": str(promo.get("id", "")),
        "name": promo.get("name"),
        "kind": kind,
        "active": promo.get("promotionStatus") == 1,
        "start_date": promo.get("sdate") or None,
        "end_date": promo.get("edate") or None,
        "tiers": tiers,
        "item_ids": [str(i) for i in promo.get("modifiersIds") or []],
        "category_ids": [str(i) for i in promo.get("catModifiersIds") or []],
        "applies_to_all_items": bool(promo.get("promotionforallitems")),
        "coupon_code": promo.get("couponcode") if promo.get("couponstatus") else None,
    }


# --- Sales report -----------------------------------------------------------------------------------------

SALES_FILTER_TEMPLATE: dict[str, Any] = {
    "supplierid": "0",
    "userid": "",
    "deviceid": "",
    "type": "all",
    "diff": "0",
    "reorderpoint": "1",
    "expensegroup": "category",
    "currentstockgroup": "item",
    "taxfillter": "byrule",
    "staffid": "",
    "receivegroupby": "supplier",
    "expensetypeid": None,
    "custids": [],
    "transfergroupby": "item",
    "transferfromname": None,
    "transfertoname": None,
    "salerepsupp": [],
    "salerepcat": [],
    "itemtype": "",
}


def sales_window(start: dt.date, end: dt.date, tz: ZoneInfo) -> dict[str, Any]:
    """stime/etime (epoch ms) for whole store-local days start..end inclusive, as the Reports page sends."""
    since = dt.datetime.combine(start, dt.time.min, tzinfo=tz)
    until = dt.datetime.combine(end + dt.timedelta(days=1), dt.time.min, tzinfo=tz)
    offset = since.utcoffset() or dt.timedelta(0)
    return {
        "stime": int(since.timestamp() * 1000),
        "etime": int(until.timestamp() * 1000) - 1,
        # Like JavaScript's Date.getTimezoneOffset(): minutes behind UTC (360 for US Central standard time).
        "timezoneOffset": -int(offset.total_seconds() // 60),
    }


def _num(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def aggregate_item_sales(rows: list[dict[str, Any]], days: int) -> list[dict[str, Any]]:
    """One row per item, from the per-item-per-customer rows /api/stats/itemselling returns.

    Columns match the aggregated CSV the bottlepos-sales-report skill produces, so tasks can switch over:
    revenue is net of refunds, units are net units, cost is unit cost x net units, margin is
    volume-weighted (total profit / total revenue), and per-unit figures are totals / units.
    """
    items: dict[str, dict[str, Any]] = {}
    for row in rows:
        code = str(row.get("itemstockcode") or "").strip()
        name = str(row.get("name") or "").strip()
        key = code or name
        if not key:
            continue
        bucket = items.setdefault(
            key,
            {
                "item_name": name,
                "stock_code": code or None,
                "category": row.get("categoryname"),
                "supplier": row.get("suppliername"),
                "current_stock": None,
                "units": 0.0,
                "gross_units": 0.0,
                "refunded_units": 0.0,
                "revenue": 0.0,
                "gross_sales": 0.0,
                "refunds": 0.0,
                "cost": 0.0,
                "discounts": 0.0,
                "tax": 0.0,
            },
        )
        net_units = _num(row.get("netqty"))
        sold = _num(row.get("soldtotal"))
        refunded = _num(row.get("refundtotal"))
        bucket["units"] += net_units
        bucket["gross_units"] += _num(row.get("soldqty"))
        bucket["refunded_units"] += _num(row.get("refundqty"))
        bucket["gross_sales"] += sold
        bucket["refunds"] += refunded
        bucket["revenue"] += sold - refunded
        bucket["cost"] += _num(row.get("item_cost")) * net_units
        bucket["discounts"] += _num(row.get("discounttotal"))
        bucket["tax"] += _num(row.get("nettaxtotal"))
        if row.get("stocklevel") is not None:
            bucket["current_stock"] = _num(row.get("stocklevel"))

    out = []
    for b in items.values():
        units, revenue, cost, discounts = b["units"], b["revenue"], b["cost"], b["discounts"]
        profit = revenue - cost
        out.append(
            {
                "item_name": b["item_name"],
                "stock_code": b["stock_code"],
                "category": b["category"],
                "supplier": b["supplier"],
                "total_units_sold": round(units, 2),
                "avg_daily_units_sold": round(units / days, 2),
                "total_revenue": round(revenue, 2),
                "avg_price": round(revenue / units, 2) if units else 0.0,
                "total_cost": round(cost, 2),
                "avg_cost": round(cost / units, 2) if units else 0.0,
                "total_profit": round(profit, 2),
                "avg_profit": round(profit / units, 2) if units else 0.0,
                "profit_margin_pct": round(profit / revenue * 100, 2) if revenue else 0.0,
                "total_discounts": round(discounts, 2),
                "avg_discount": round(discounts / units, 2) if units else 0.0,
                "gross_units_sold": round(b["gross_units"], 2),
                "refunded_units": round(b["refunded_units"], 2),
                "gross_sales": round(b["gross_sales"], 2),
                "refunds": round(b["refunds"], 2),
                "tax": round(b["tax"], 2),
                "current_stock": b["current_stock"],
            }
        )
    out.sort(key=lambda r: r["total_revenue"], reverse=True)
    return out


# --- Client ---------------------------------------------------------------------------------------------


class BottlePOSClient:
    """One shared, lazily logged-in session against the BottlePOS admin API."""

    def __init__(self, settings: Settings, http: httpx.AsyncClient | None = None) -> None:
        assert settings.bottlepos_url and settings.bottlepos_username and settings.bottlepos_password
        self._settings = settings
        self._username = settings.bottlepos_username
        self._password_hash = hashlib.sha256(
            settings.bottlepos_password.get_secret_value().encode()
        ).hexdigest()
        self._owns_http = http is None
        self._http = http or httpx.AsyncClient(
            base_url=str(settings.bottlepos_url).rstrip("/"),
            follow_redirects=False,
            timeout=httpx.Timeout(settings.bottlepos_timeout_seconds),
        )
        self._login_lock = asyncio.Lock()
        self._logged_in = False
        self.tz = ZoneInfo(settings.bottlepos_timezone)

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    # -- transport --

    async def _post(self, action: str, payload: Any, timeout: float) -> dict[str, Any]:
        try:
            async with asyncio.timeout(timeout):
                response = await self._http.post(
                    f"/api/{action}",
                    data={"data": json.dumps(payload)},
                )
        except TimeoutError as exc:
            raise BottlePOSTimeoutError(f"BottlePOS did not answer {action} within {timeout:g}s") from exc
        except httpx.HTTPError as exc:
            raise BottlePOSError(f"BottlePOS request {action} failed: {type(exc).__name__}") from exc
        if response.status_code in (401, 403):
            raise BottlePOSAuthError(f"BottlePOS refused {action} (HTTP {response.status_code})")
        if response.status_code >= 400:
            raise BottlePOSError(f"BottlePOS returned HTTP {response.status_code} for {action}")
        try:
            body = response.json()
        except ValueError as exc:
            # The site answers an expired session with its HTML sign-in page.
            raise BottlePOSAuthError(f"BottlePOS returned a non-JSON page for {action}") from exc
        if not isinstance(body, dict):
            raise BottlePOSError(f"unexpected BottlePOS response shape for {action}")
        return body

    async def _login(self) -> None:
        payload = {
            "username": self._username,
            "password": self._password_hash,
            "start_date": int(time.time() * 1000),
        }
        body = await self._post("auth", payload, self._settings.bottlepos_timeout_seconds)
        code = str(body.get("errorCode", ""))
        if code and code.upper() != "OK":
            raise BottlePOSAuthError(f"BottlePOS sign-in was rejected ({code})")
        self._logged_in = True
        logger.info("signed in to BottlePOS")

    async def _ensure_login(self, force: bool = False) -> None:
        async with self._login_lock:
            if force or not self._logged_in:
                self._logged_in = False
                await self._login()

    async def call(self, action: str, payload: Any, *, timeout: float | None = None) -> CallResult:
        """POST one admin API action, signing in first and re-signing in once on an auth failure."""
        timeout = timeout or self._settings.bottlepos_timeout_seconds
        await self._ensure_login()
        for attempt in (1, 2):
            try:
                body = await self._post(action, payload, timeout)
            except BottlePOSAuthError:
                if attempt == 2:
                    raise
                await self._ensure_login(force=True)
                continue
            code = str(body.get("errorCode", ""))
            message = str(body.get("error", ""))
            if code and code.upper() != "OK":
                if attempt == 1 and any(h in f"{code} {message}".lower() for h in AUTH_HINTS):
                    await self._ensure_login(force=True)
                    continue
                raise BottlePOSError(f"BottlePOS rejected {action}: {message or code}")
            return CallResult(body.get("data"), message or "OK")
        raise BottlePOSError(f"BottlePOS call {action} failed")  # pragma: no cover - loop always returns

    @staticmethod
    def _records(data: Any) -> list[dict[str, Any]]:
        values = data.values() if isinstance(data, dict) else data if isinstance(data, list) else []
        return [v for v in values if isinstance(v, dict)]

    # -- items --

    async def search_items(self, filters: dict[str, Any]) -> list[dict[str, Any]]:
        payload = copy.deepcopy(ITEM_SEARCH_TEMPLATE)
        payload.update(filters)
        result = await self.call("items/search", payload)
        items = self._records(result.data)
        items.sort(key=lambda i: (i.get("sort_index") is None, i.get("sort_index") or 0, str(i.get("name"))))
        return items

    async def find_item(self, code: str, item_id: str | None = None) -> dict[str, Any]:
        """Exactly one item by SKU/UPC (stock code), optionally pinned to an item ID."""
        matches = await self.search_items({"code": code})
        exact = [
            i
            for i in matches
            if code in {str(i.get("code")), str(i.get("upcfull"))}
            or any(code in {str(sc.get("code")), str(sc.get("upcfull"))} for sc in i.get("stock_codes") or [])
        ]
        candidates = exact or matches
        if item_id is not None:
            candidates = [i for i in candidates if str(i.get("id")) == str(item_id)]
        if not candidates:
            raise BottlePOSError(f"no item found with code {code!r}")
        if len(candidates) > 1:
            names = ", ".join(f"{i.get('id')}: {i.get('name')}" for i in candidates[:10])
            raise BottlePOSError(f"code {code!r} matches {len(candidates)} items ({names}); pass item_id")
        return candidates[0]

    async def edit_item(self, item: dict[str, Any]) -> CallResult:
        return await self.call("items/edit", item_edit_payload(item))

    async def set_stock(self, item_id: str, stock_code_id: str, amount: str) -> CallResult:
        return await self.call(
            "stock/set",
            {
                "storeditemid": str(item_id),
                "locationid": str(self._settings.bottlepos_location_id),
                "amount": amount,
                "stock_code_id": str(stock_code_id),
            },
        )

    # -- promotions --

    async def list_promotions(self) -> list[dict[str, Any]]:
        result = await self.call("stock/promotions/get", {})
        promos = []
        if isinstance(result.data, dict):
            for key, promo in result.data.items():
                if isinstance(promo, dict):
                    promos.append(
                        {"id": str(promo.get("id", key)), **{k: v for k, v in promo.items() if k != "id"}}
                    )
        promos.sort(key=lambda p: int(p["id"]) if str(p["id"]).isdigit() else 0)
        return promos

    async def create_promotion(self, promo: dict[str, Any]) -> CallResult:
        return await self.call("stock/promotions/set", promo)

    async def delete_promotion(self, promotion_id: str) -> CallResult:
        return await self.call("stock/promotions/delete", {"id": str(promotion_id)})

    # -- sales --

    async def item_sales(self, start: dt.date, end: dt.date, timeout: float) -> list[dict[str, Any]]:
        payload = {**sales_window(start, end, self.tz), **SALES_FILTER_TEMPLATE}
        result = await self.call("stats/itemselling", payload, timeout=timeout)
        return self._records(result.data)
