"""MCP tools for BottlePOS: inventory, sales, promotions (discounts), stock counts and prices."""

from __future__ import annotations

import datetime as dt
import logging
import time
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, Literal

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from spotmcp.bottlepos import (
    BottlePOSClient,
    BottlePOSError,
    aggregate_item_sales,
    build_promotion,
    price_margin_markup,
    summarize_promotion,
)
from spotmcp.config import Settings

audit = logging.getLogger("spotmcp.audit")

READ = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)
WRITE = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)
CREATE = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False
)
DELETE = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False
)

MAX_SALES_DAYS = 92


def _caller() -> str:
    token = get_access_token()
    return token.client_id if token else "anonymous"


def _audit(tool: str, outcome: str, started: float, **fields: Any) -> None:
    audit.info(
        "tool call",
        extra={
            "audit": {
                "tool": tool,
                "client_id": _caller(),
                "outcome": outcome,
                "duration_ms": round((time.monotonic() - started) * 1000, 1),
                **fields,
            }
        },
    )


def _decimal(value: str | float, field: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        raise ToolError(f"{field} must be a number") from None
    if not result.is_finite():
        raise ToolError(f"{field} must be a finite number")
    return result


def summarize_item(item: dict[str, Any]) -> dict[str, Any]:
    stock_codes = [
        {
            "stock_code_id": str(sc.get("id")),
            "code": sc.get("code"),
            "upc": sc.get("upcfull"),
            "qty_on_hand": _float(sc.get("stocklevel")),
        }
        for sc in item.get("stock_codes") or []
    ]
    total = item.get("total_stock")
    return {
        "item_id": str(item.get("id")),
        "code": item.get("code"),
        "name": item.get("name"),
        "category": item.get("category_name") or None,
        "category_id": str(item.get("categoryid")) if item.get("categoryid") not in (None, "") else None,
        "supplier": item.get("supplier_name") or None,
        "supplier_id": str(item.get("supplierid")) if item.get("supplierid") not in (None, "") else None,
        "price": item.get("price"),
        "web_price": item.get("webprice"),
        "cost": item.get("cost"),
        "margin_pct": item.get("margin"),
        "markup_pct": item.get("markup"),
        "qty_on_hand": _float(total)
        if total not in (None, "")
        else sum(sc["qty_on_hand"] or 0 for sc in stock_codes),
        "stock_codes": stock_codes,
        "units_per_case": item.get("unitspercase"),
        "reorder_point": item.get("reorder_point"),
        "reorder_value": item.get("reorder_value"),
        "rank": item.get("itemrank") or None,
        "vendor_item_no": item.get("vendoritemno") or None,
        "closeout": bool(item.get("closeout")),
        "show_on_web": bool(item.get("showtoweb")),
        "do_not_discount": bool(item.get("donotdiscountitem")),
        "exclude_from_promotions": bool(item.get("excludefrompromotion")),
        "tags": item.get("itemtags") or [],
    }


def _float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _range(low: float | None, high: float | None) -> dict[str, str]:
    return {"from": "" if low is None else f"{low:g}", "to": "" if high is None else f"{high:g}"}


def register_bottlepos_tools(server: MCPServer, settings: Settings, pos: BottlePOSClient) -> None:
    async def run(tool: str, started: float, coro: Any, **fields: Any) -> Any:
        try:
            return await coro
        except BottlePOSError as exc:
            _audit(tool, "error", started, error=str(exc), **fields)
            raise ToolError(str(exc)) from exc

    # ---------------------------------------------------------------- reads

    @server.tool(
        title="Search inventory",
        description="Search BottlePOS items by name, code (SKU/UPC), category, supplier, vendor and "
        "ranges of price, cost, margin % and quantity on hand. At least one filter is required. "
        "Returns price, cost, margin and stock for each match.",
        annotations=READ,
    )
    async def search_inventory(
        name: Annotated[str | None, Field(description="Part of the item name")] = None,
        code: Annotated[str | None, Field(description="SKU / UPC / stock code")] = None,
        category_id: Annotated[str | None, Field(description="BottlePOS category ID")] = None,
        supplier_id: Annotated[str | None, Field(description="BottlePOS supplier ID")] = None,
        vendor_name: Annotated[str | None, Field(description="Vendor name")] = None,
        vendor_item_no: Annotated[str | None, Field(description="Vendor item number")] = None,
        price_min: float | None = None,
        price_max: float | None = None,
        cost_min: float | None = None,
        cost_max: float | None = None,
        margin_min: Annotated[float | None, Field(description="Minimum margin %")] = None,
        margin_max: Annotated[float | None, Field(description="Maximum margin %")] = None,
        qty_on_hand_min: float | None = None,
        qty_on_hand_max: float | None = None,
        closeout_only: bool = False,
        limit: Annotated[int, Field(ge=1, le=5000, description="Maximum items to return")] = 200,
    ) -> dict[str, Any]:
        started = time.monotonic()
        filters: dict[str, Any] = {
            "name": name or "",
            "code": code or "",
            "categoryid": category_id or "",
            "supplierid": supplier_id or "",
            "vendorname": vendor_name or "",
            "vendoritemno": vendor_item_no or "",
            "price": _range(price_min, price_max),
            "cost": _range(cost_min, cost_max),
            "margin": _range(margin_min, margin_max),
            "qtyonhand": _range(qty_on_hand_min, qty_on_hand_max),
            "closeout": closeout_only,
        }
        has_filter = closeout_only or any(
            (v if isinstance(v, str) else v["from"] or v["to"]) for k, v in filters.items() if k != "closeout"
        )
        if not has_filter:
            _audit("search_inventory", "invalid_parameters", started)
            raise ToolError("give at least one filter (BottlePOS returns nothing for an empty search)")
        items = await run("search_inventory", started, pos.search_items(filters))
        _audit("search_inventory", "ok", started, matched=len(items))
        return {
            "total_matched": len(items),
            "truncated": len(items) > limit,
            "items": [summarize_item(i) for i in items[:limit]],
        }

    @server.tool(
        title="Get an item",
        description="Get one BottlePOS item by its code (SKU/UPC), with price, cost, margin and stock per "
        "stock code. Pass item_id too when a code matches more than one item.",
        annotations=READ,
    )
    async def get_item(
        code: Annotated[str, Field(min_length=1, description="SKU / UPC / stock code")],
        item_id: Annotated[str | None, Field(description="Item ID, to pick one of several matches")] = None,
    ) -> dict[str, Any]:
        started = time.monotonic()
        item = await run("get_item", started, pos.find_item(code, item_id), code=code)
        _audit("get_item", "ok", started, code=code, item_id=str(item.get("id")))
        return {"item": summarize_item(item)}

    @server.tool(
        title="Sales report by item",
        description="Item sales for whole store-local days start_date..end_date inclusive "
        "(America/Chicago), the same data as Reports > Sales Report > Item Sales, totalled per item: units, "
        "revenue, cost, profit, margin %, discounts, refunds and current stock, sorted by revenue. "
        f"At most {MAX_SALES_DAYS} days.",
        annotations=READ,
    )
    async def get_sales_report(
        start_date: Annotated[dt.date, Field(description="First day, YYYY-MM-DD")],
        end_date: Annotated[dt.date, Field(description="Last day (inclusive), YYYY-MM-DD")],
        category: Annotated[
            str | None, Field(description="Only this category name (exact, any case)")
        ] = None,
        supplier: Annotated[
            str | None, Field(description="Only this supplier name (exact, any case)")
        ] = None,
        limit: Annotated[int, Field(ge=1, le=10000, description="Maximum item rows to return")] = 2000,
    ) -> dict[str, Any]:
        started = time.monotonic()
        days = (end_date - start_date).days + 1
        if days < 1:
            raise ToolError("end_date must be on or after start_date")
        if days > MAX_SALES_DAYS:
            raise ToolError(f"the window is {days} days; the maximum is {MAX_SALES_DAYS}")
        rows = await run(
            "get_sales_report",
            started,
            pos.item_sales(start_date, end_date, settings.bottlepos_report_timeout_seconds),
        )
        items = aggregate_item_sales(rows, days)
        if category:
            items = [i for i in items if str(i["category"] or "").lower() == category.lower()]
        if supplier:
            items = [i for i in items if str(i["supplier"] or "").lower() == supplier.lower()]
        totals = {
            key: round(sum(i[key] for i in items), 2)
            for key in ("total_units_sold", "total_revenue", "total_cost", "total_profit", "total_discounts")
        }
        totals["profit_margin_pct"] = (
            round(totals["total_profit"] / totals["total_revenue"] * 100, 2)
            if totals["total_revenue"]
            else 0.0
        )
        _audit("get_sales_report", "ok", started, days=days, items=len(items))
        return {
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "days": days,
            "timezone": settings.bottlepos_timezone,
            "item_count": len(items),
            "truncated": len(items) > limit,
            "totals": totals,
            "items": items[:limit],
        }

    @server.tool(
        title="List discounts",
        description="List BottlePOS promotions (the store's discounts): ID, name, kind (percent or "
        "multibuy), tiers, dates, active flag and the items or categories each applies to.",
        annotations=READ,
    )
    async def list_discounts(
        active_only: Annotated[bool, Field(description="Only promotions switched on")] = False,
        name_contains: Annotated[str | None, Field(description="Filter by part of the name")] = None,
    ) -> dict[str, Any]:
        started = time.monotonic()
        promos = [summarize_promotion(p) for p in await run("list_discounts", started, pos.list_promotions())]
        if active_only:
            promos = [p for p in promos if p["active"]]
        if name_contains:
            promos = [p for p in promos if name_contains.lower() in str(p["name"]).lower()]
        _audit("list_discounts", "ok", started, count=len(promos))
        return {"discounts": promos}

    if not settings.bottlepos_write_tools:
        return

    # ---------------------------------------------------------------- writes

    @server.tool(
        title="Create a discount",
        description="Create a BottlePOS promotion. kind 'percent': value is the percent off (quantity is "
        "usually 1). kind 'multibuy': quantity items for value dollars, e.g. 2 for 1.09. Applies to the "
        "given item IDs and/or category IDs. Returns the new discount as BottlePOS stored it.",
        annotations=CREATE,
    )
    async def create_discount(
        name: Annotated[str, Field(min_length=1, max_length=100)],
        kind: Literal["percent", "multibuy"],
        value: Annotated[float, Field(gt=0, description="Percent off, or the multibuy price in dollars")],
        start_date: dt.date,
        end_date: dt.date,
        quantity: Annotated[int, Field(ge=1, le=1000, description="Items needed for the deal")] = 1,
        item_ids: Annotated[
            list[str | int] | None, Field(description="Item IDs the discount applies to")
        ] = None,
        category_ids: Annotated[
            list[str | int] | None, Field(description="Category IDs it applies to")
        ] = None,
        active: bool = True,
    ) -> dict[str, Any]:
        started = time.monotonic()
        amount = _decimal(value, "value")
        if kind == "percent" and amount > 100:
            raise ToolError("a percent discount cannot be over 100")
        if end_date < start_date:
            raise ToolError("end_date must be on or after start_date")
        existing = await run("create_discount", started, pos.list_promotions())
        if any(str(p.get("name", "")).strip().lower() == name.strip().lower() for p in existing):
            _audit("create_discount", "invalid_parameters", started, name=name)
            raise ToolError(f"a discount named {name!r} already exists")
        promo = build_promotion(
            name=name.strip(),
            kind=kind,
            value=amount,
            quantity=quantity,
            start=start_date,
            end=end_date,
            item_ids=[str(i) for i in item_ids or []],
            category_ids=[str(i) for i in category_ids or []],
            active=active,
        )
        await run("create_discount", started, pos.create_promotion(promo), name=name)
        # The create call answers only `true`; find the new record by name to return its ID.
        after = await run("create_discount", started, pos.list_promotions())
        created = [p for p in after if str(p.get("name", "")).strip() == name.strip()]
        if not created:
            _audit("create_discount", "error", started, name=name, error="not found after create")
            raise ToolError("BottlePOS accepted the discount but it does not appear in the list")
        record = summarize_promotion(max(created, key=lambda p: int(p["id"]) if p["id"].isdigit() else 0))
        _audit("create_discount", "ok", started, discount_id=record["id"], name=name)
        return {"created": True, "discount": record}

    @server.tool(
        title="Delete a discount",
        description="Permanently delete a BottlePOS promotion by ID. Returns the deleted record.",
        annotations=DELETE,
    )
    async def delete_discount(
        discount_id: Annotated[str, Field(pattern=r"^\d{1,10}$", description="Promotion ID")],
    ) -> dict[str, Any]:
        started = time.monotonic()
        before = await run("delete_discount", started, pos.list_promotions())
        target = next((p for p in before if p["id"] == discount_id), None)
        if target is None:
            _audit("delete_discount", "not_found", started, discount_id=discount_id)
            raise ToolError(f"discount {discount_id} not found")
        await run("delete_discount", started, pos.delete_promotion(discount_id), discount_id=discount_id)
        after = await run("delete_discount", started, pos.list_promotions())
        verified = all(p["id"] != discount_id for p in after)
        _audit("delete_discount", "ok" if verified else "error", started, discount_id=discount_id)
        if not verified:
            raise ToolError(f"BottlePOS accepted the delete but discount {discount_id} is still listed")
        return {"deleted": True, "discount": summarize_promotion(target)}

    @server.tool(
        title="Set inventory count",
        description="Set the on-hand quantity of an item (the admin Inventory > Edit Stock action). Identify "
        "the item by code; pass stock_code_id when the item has several stock codes. Returns before/after.",
        annotations=WRITE,
    )
    async def set_inventory_count(
        code: Annotated[str, Field(min_length=1, description="SKU / UPC / stock code")],
        quantity: Annotated[float, Field(ge=-100000, le=100000, description="New on-hand quantity")],
        item_id: Annotated[str | None, Field(description="Item ID, when the code matches several")] = None,
        stock_code_id: Annotated[str | None, Field(description="Which stock code to set")] = None,
    ) -> dict[str, Any]:
        started = time.monotonic()
        item = await run("set_inventory_count", started, pos.find_item(code, item_id), code=code)
        codes = item.get("stock_codes") or []
        if stock_code_id is not None:
            codes = [sc for sc in codes if str(sc.get("id")) == str(stock_code_id)]
        elif len(codes) > 1:
            listed = ", ".join(f"{sc.get('id')} ({sc.get('code')})" for sc in codes)
            raise ToolError(f"item {item.get('id')} has several stock codes ({listed}); pass stock_code_id")
        if not codes:
            raise ToolError("no matching stock code on this item")
        sc = codes[0]
        before = _float(sc.get("stocklevel"))
        amount = f"{_decimal(quantity, 'quantity'):.2f}"
        result = await run(
            "set_inventory_count",
            started,
            pos.set_stock(str(item["id"]), str(sc.get("id")), amount),
            item_id=str(item.get("id")),
        )
        refreshed = await run("set_inventory_count", started, pos.find_item(code, str(item["id"])))
        after_sc: dict[str, Any] = next(
            (s for s in refreshed.get("stock_codes") or [] if str(s.get("id")) == str(sc.get("id"))), {}
        )
        after = _float(after_sc.get("stocklevel"))
        verified = after is not None and abs(after - float(amount)) < 0.005
        warning = None if result.message.upper() == "OK" else result.message
        _audit(
            "set_inventory_count",
            "ok" if verified else "error",
            started,
            item_id=str(item.get("id")),
            stock_code_id=str(sc.get("id")),
            before=before,
            after=after,
            warning=warning,
        )
        return {
            "item_id": str(item.get("id")),
            "name": item.get("name"),
            "stock_code_id": str(sc.get("id")),
            "before": before,
            "after": after,
            "verified": verified,
            "warning": warning,
        }

    @server.tool(
        title="Set unit price",
        description="Change an item's retail price. Margin and markup are recalculated from the item's cost "
        "the way BottlePOS stores them; the web price is unchanged unless also_web_price is true.",
        annotations=WRITE,
    )
    async def set_unit_price(
        code: Annotated[str, Field(min_length=1, description="SKU / UPC / stock code")],
        price: Annotated[float, Field(gt=0, lt=100000, description="New price in dollars")],
        item_id: Annotated[str | None, Field(description="Item ID, when the code matches several")] = None,
        also_web_price: bool = False,
    ) -> dict[str, Any]:
        started = time.monotonic()
        new_price = _decimal(price, "price").quantize(Decimal("0.01"))
        item = await run("set_unit_price", started, pos.find_item(code, item_id), code=code)
        before = {k: item.get(k) for k in ("price", "webprice", "margin", "markup")}
        cost = _decimal(item.get("cost") or "0", "cost")
        margin, markup = price_margin_markup(new_price, cost)
        updated = {**item, "price": str(new_price), "margin": margin, "markup": markup}
        if also_web_price:
            updated["webprice"] = str(new_price)
        await run("set_unit_price", started, pos.edit_item(updated), item_id=str(item.get("id")))
        refreshed = await run("set_unit_price", started, pos.find_item(code, str(item["id"])))
        after = {k: refreshed.get(k) for k in ("price", "webprice", "margin", "markup")}
        verified = _decimal(after["price"] or "0", "price") == new_price
        _audit(
            "set_unit_price",
            "ok" if verified else "error",
            started,
            item_id=str(item.get("id")),
            before=before["price"],
            after=after["price"],
        )
        return {
            "item_id": str(item.get("id")),
            "name": item.get("name"),
            "cost": item.get("cost"),
            "before": before,
            "after": after,
            "verified": verified,
        }
