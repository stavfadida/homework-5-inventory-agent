from datetime import date
from decimal import Decimal

import pytest

from inventory_agent.domain import (
    InventoryError,
    Receipt,
    average_daily_demand,
    calculate_basket_cost,
    eoq_quantity,
    feasible_quantity,
    project_stockout,
    validate_quantity,
)


def test_eoq_reference_example_is_100():
    assert eoq_quantity(1000, 10, 2) == Decimal("100")


def test_pack_rounding_uses_feasible_upward_integer():
    assert feasible_quantity(101, pack_size=10, moq_units=20) == 110
    assert feasible_quantity(29, pack_size=5, moq_units=20) == 30


def test_all_unit_price_break_is_applied_to_entire_line():
    breaks = [{"minimum_units": 1, "unit_price": "1.00"},
              {"minimum_units": 500, "unit_price": "0.95"}]
    offers = {"PEN-BLU": {"pack_size": 10, "moq_units": 20, "price_breaks": breaks}}
    supplier = {"minimum_merchandise": "100", "ordering_fee": "20",
                "shipping_fee": "30", "free_shipping_threshold": "600"}
    result = calculate_basket_cost([{"sku": "PEN-BLU", "quantity_units": 500}], offers, supplier)
    assert result["merchandise_total"] == Decimal("475.00")


def test_supplier_minimum_and_pack_moq_are_validated():
    offer = {"pack_size": 10, "moq_units": 20,
             "price_breaks": [{"minimum_units": 1, "unit_price": "1.00"}]}
    supplier = {"minimum_merchandise": "100", "ordering_fee": "20",
                "shipping_fee": "30", "free_shipping_threshold": "600"}
    with pytest.raises(InventoryError, match="MOQ or pack"):
        calculate_basket_cost([{"sku": "PEN-BLU", "quantity_units": 105}],
                              {"PEN-BLU": offer}, supplier)
    with pytest.raises(InventoryError, match="minimum"):
        calculate_basket_cost([{"sku": "PEN-BLU", "quantity_units": 20}],
                              {"PEN-BLU": offer}, supplier)


def test_zero_demand_has_zero_eoq_and_no_stockout():
    assert eoq_quantity(0, 10, 2) == 0
    result = project_stockout(on_hand=0, daily_demand=0, start_date=date(2026, 3, 1))
    assert result["stockout_date"] is None
    assert result["zero_demand"] is True


def test_annotated_exclusion_keeps_90_day_denominator_and_removes_aggregate():
    observations = [
        {"sales_date": "2026-02-14", "units_sold": 920, "annotation": "one-off extra sale"},
        {"sales_date": "2026-02-15", "units_sold": 10, "annotation": None},
    ]
    included = average_daily_demand(observations, end_date=date(2026, 3, 1), days=90)
    excluded = average_daily_demand(observations, end_date=date(2026, 3, 1), days=90,
                                    exclude_sales_ids=["2026-02-14"])
    assert included["days"] == excluded["days"] == 90
    assert excluded["daily_demand"] == Decimal(10) / Decimal(90)
    assert excluded["annual_demand"] == excluded["daily_demand"] * 365
    with pytest.raises(InventoryError, match="annotated in-window"):
        average_daily_demand(observations, end_date=date(2026, 3, 1), days=90,
                             exclude_sales_ids=["2026-02-15"])


def test_desk_consolidation_is_620_and_three_orders_are_750():
    supplier = {"minimum_merchandise": "100", "ordering_fee": "20",
                "shipping_fee": "30", "free_shipping_threshold": "600"}
    offers = {
        "PEN-BLU": {"pack_size": 10, "moq_units": 20,
                     "price_breaks": [{"minimum_units": 1, "unit_price": "1.00"}]},
        "NOTE-A5": {"pack_size": 5, "moq_units": 20,
                     "price_breaks": [{"minimum_units": 1, "unit_price": "3.00"}]},
        "MARK-SET": {"pack_size": 10, "moq_units": 20,
                     "price_breaks": [{"minimum_units": 1, "unit_price": "2.00"}]},
    }
    lines = [{"sku": sku, "quantity_units": 100} for sku in offers]
    combined = calculate_basket_cost(lines, offers, supplier)
    split = sum((calculate_basket_cost([line], offers, supplier)["order_total"] for line in lines), Decimal(0))
    assert combined["order_total"] == Decimal("620.00")
    assert split == Decimal("750.00")


@pytest.mark.parametrize("quantity", [0, -1, 1.5, True, "10"])
def test_invalid_quantities_are_rejected(quantity):
    with pytest.raises(InventoryError):
        validate_quantity(quantity)


def test_cumulative_cap_shrinks_in_full_packs_or_returns_zero():
    assert feasible_quantity(500, pack_size=25, moq_units=50, cap_remaining=475) == 475
    assert feasible_quantity(500, pack_size=25, moq_units=50, cap_remaining=40) == 0


def test_stockout_projection_credits_receipt_at_start_of_due_date():
    result = project_stockout(
        on_hand=20, daily_demand=10, start_date=date(2026, 3, 1),
        receipts=[Receipt(date(2026, 3, 3), 20)], horizon_days=6,
    )
    assert result["stockout_date"] == "2026-03-05"
    assert result["days_until_stockout"] == 4

