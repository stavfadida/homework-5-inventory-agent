"""Pure Decimal-based inventory calculations used by InventoryService."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP, localcontext
from typing import Any, Iterable, Mapping, Sequence

ZERO = Decimal("0")
ONE = Decimal("1")
CENT = Decimal("0.01")
DEFAULT_HOLDING_RATE = Decimal("0.25")
DEFAULT_ORDERING_COST = Decimal("10.00")


class InventoryError(ValueError):
    """Raised when a deterministic inventory operation has invalid input."""


def money(value: Any) -> Decimal:
    """Convert API numeric values without introducing binary float arithmetic."""
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def displayed_money(value: Any) -> str:
    return format(money(value).quantize(CENT, rounding=ROUND_HALF_UP), ".2f")


def ceil_int(value: Decimal) -> int:
    return int(value.to_integral_value(rounding=ROUND_CEILING))


def round_pack(quantity: int, pack_size: int, *, upward: bool) -> int:
    if pack_size <= 0:
        raise InventoryError("pack_size must be positive")
    if quantity <= 0:
        return 0
    packs, remainder = divmod(quantity, pack_size)
    if upward and remainder:
        packs += 1
    return packs * pack_size


def eoq_quantity(annual_demand: Any, ordering_cost: Any, annual_holding_cost: Any) -> Decimal:
    """EOQ = sqrt(2*D*S/H), preserving Decimal arithmetic throughout."""
    demand, order_cost, holding = map(money, (annual_demand, ordering_cost, annual_holding_cost))
    if demand < ZERO or order_cost < ZERO or holding < ZERO:
        raise InventoryError("EOQ inputs cannot be negative")
    if demand == ZERO or order_cost == ZERO or holding == ZERO:
        return ZERO
    with localcontext() as ctx:
        ctx.prec = 32
        return (Decimal(2) * demand * order_cost / holding).sqrt()


def average_daily_demand(
    observations: Sequence[Mapping[str, Any]],
    *,
    end_date: date,
    days: int = 90,
    exclude_sales_ids: Iterable[str] = (),
) -> dict[str, Any]:
    """Average the fixed calendar window; absent records count as zero.

    A sales ID is the ISO sales_date for the selected SKU. Only a dated row with
    a non-empty annotation in the requested window may be excluded. Removing a
    daily aggregate removes its ordinary units too; the denominator remains 90.
    """
    if not 1 <= days <= 180:
        raise InventoryError("days must be between 1 and 180")
    start = end_date - timedelta(days=days - 1)
    by_id: dict[str, Mapping[str, Any]] = {}
    for row in observations:
        sid = str(row["sales_date"])
        day = date.fromisoformat(sid[:10])
        if start <= day <= end_date:
            by_id[sid[:10]] = row
    excluded = set(exclude_sales_ids)
    for sid in excluded:
        row = by_id.get(sid)
        if row is None or not str(row.get("annotation") or "").strip():
            raise InventoryError(f"sales ID {sid!r} is not an annotated in-window record")
    total = sum(
        (Decimal(str(row.get("units_sold", 0))) for sid, row in by_id.items() if sid not in excluded),
        ZERO,
    )
    # Missing dates and excluded dates both contribute zero, but remain in days.
    average = total / Decimal(days)
    annual = average * Decimal(365)
    return {
        "window_start": start.isoformat(),
        "window_end": end_date.isoformat(),
        "days": days,
        "observed_days": len(by_id),
        "excluded_sales_ids": sorted(excluded),
        "excluded_daily_aggregates": sorted(excluded),
        "daily_demand": average,
        "annual_demand": annual,
    }


def reorder_point(daily_demand: Any, lead_days: int, safety_stock: int) -> int:
    demand = money(daily_demand)
    if demand < ZERO or lead_days < 0 or safety_stock < 0:
        raise InventoryError("demand, lead_days and safety_stock cannot be negative")
    return ceil_int(demand * lead_days) + safety_stock


@dataclass(frozen=True)
class Receipt:
    due_on: date
    quantity: int


def project_stockout(
    *,
    on_hand: int,
    daily_demand: Any,
    start_date: date,
    receipts: Sequence[Receipt] = (),
    horizon_days: int = 366,
) -> dict[str, Any]:
    """Project physical stock, crediting receipts at the start of their due date."""
    demand = money(daily_demand)
    if on_hand < 0 or demand < ZERO or horizon_days < 1:
        raise InventoryError("invalid stockout projection inputs")
    if demand == ZERO:
        return {"stockout_date": None, "days_until_stockout": None, "zero_demand": True,
                "horizon_days": horizon_days, "inevitable_delivery_gap": False}
    receipt_map: dict[date, int] = {}
    for receipt in receipts:
        if receipt.quantity < 0:
            raise InventoryError("receipt quantity cannot be negative")
        effective_date = max(receipt.due_on, start_date)
        if effective_date < start_date + timedelta(days=horizon_days):
            receipt_map[effective_date] = receipt_map.get(effective_date, 0) + receipt.quantity
    stock = Decimal(on_hand)
    for offset in range(horizon_days):
        current = start_date + timedelta(days=offset)
        stock += receipt_map.get(current, 0)  # Due receipts arrive before that day's demand.
        stock -= demand
        if stock < ZERO:
            return {"stockout_date": current.isoformat(), "days_until_stockout": offset,
                    "zero_demand": False, "horizon_days": horizon_days,
                    "inevitable_delivery_gap": False}
    return {"stockout_date": None, "days_until_stockout": None, "zero_demand": False,
            "horizon_days": horizon_days, "inevitable_delivery_gap": False}


def validate_quantity(quantity: Any) -> int:
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
        raise InventoryError("quantity_units must be a positive integer")
    return quantity


def feasible_quantity(quantity: int, *, pack_size: int, moq_units: int, cap_remaining: int | None = None) -> int:
    validate_quantity(quantity)
    if pack_size <= 0 or moq_units <= 0:
        raise InventoryError("pack size and MOQ must be positive")
    result = round_pack(max(quantity, moq_units), pack_size, upward=True)
    if cap_remaining is not None and result > cap_remaining:
        result = round_pack(cap_remaining, pack_size, upward=False)
        if result < moq_units:
            return 0
    return result


def price_at_quantity(price_breaks: Sequence[Mapping[str, Any]], quantity: int) -> Decimal:
    applicable = [b for b in price_breaks if int(b["minimum_units"]) <= quantity]
    if not applicable:
        raise InventoryError("no supplier price is configured for this quantity")
    return money(max(applicable, key=lambda b: int(b["minimum_units"]))["unit_price"])


def calculate_basket_cost(
    lines: Sequence[Mapping[str, Any]],
    offers: Mapping[str, Mapping[str, Any]],
    supplier: Mapping[str, Any],
) -> dict[str, Any]:
    """Cost one supplier basket: all-unit prices and one set of order fees."""
    if not lines:
        raise InventoryError("at least one line is required")
    seen: set[str] = set()
    merchandise = ZERO
    priced_lines: list[dict[str, Any]] = []
    for line in lines:
        sku = str(line["sku"])
        qty = validate_quantity(line["quantity_units"])
        if sku in seen:
            raise InventoryError(f"duplicate SKU line: {sku}")
        seen.add(sku)
        offer = offers.get(sku)
        if offer is None:
            raise InventoryError(f"supplier does not offer {sku}")
        pack, moq = int(offer["pack_size"]), int(offer["moq_units"])
        if qty < moq or qty % pack:
            raise InventoryError(f"{sku} quantity violates MOQ or pack size")
        unit_price = price_at_quantity(offer["price_breaks"], qty).quantize(CENT)
        line_total = money(unit_price * qty).quantize(CENT)
        merchandise += line_total
        priced_lines.append({"sku": sku, "quantity_units": qty,
                             "unit_price": unit_price, "line_total": line_total})
    minimum = money(supplier["minimum_merchandise"])
    if merchandise < minimum:
        raise InventoryError("supplier merchandise minimum not met")
    ordering_fee = money(supplier["ordering_fee"])
    shipping_fee = money(supplier["shipping_fee"])
    threshold = money(supplier["free_shipping_threshold"])
    if threshold > ZERO and merchandise >= threshold:
        shipping_fee = ZERO
    total = merchandise + ordering_fee + shipping_fee
    return {"lines": priced_lines, "merchandise_total": merchandise.quantize(CENT),
            "ordering_fee": ordering_fee.quantize(CENT), "shipping_fee": shipping_fee.quantize(CENT),
            "order_total": total.quantize(CENT)}
