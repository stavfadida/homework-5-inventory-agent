"""Supabase-backed deterministic service for Homework 5 Stage 2."""

from __future__ import annotations

import json
import os
import re
import uuid
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Callable, Mapping, Sequence

from .domain import (
    DEFAULT_HOLDING_RATE,
    DEFAULT_ORDERING_COST,
    InventoryError,
    Receipt,
    average_daily_demand,
    calculate_basket_cost,
    ceil_int,
    eoq_quantity,
    feasible_quantity,
    money,
    project_stockout,
    reorder_point as calculate_reorder_point,
    round_pack,
    validate_quantity,
)

Scenario = str
SCENARIOS = {"disruption", "anomaly", "consolidation", "budget", "injection"}
SCENARIO_SKUS: dict[str, set[str] | None] = {
    "disruption": {"PAPER-A4"},
    "anomaly": {"PEN-BLU"},
    "consolidation": {"PEN-BLU", "NOTE-A5", "MARK-SET"},
    "budget": None,
    "injection": {"PAPER-A4"},
}
_LEAD_DELAY = re.compile(r"lead time from\s+(\d+)\s+days to\s+(\d+)\s+days", re.IGNORECASE)
_RANDOM_DELAY = re.compile(
    r"for SKU\s+([^\s:,]+)[:,]?\s+lead time from\s+(\d+)\s+days to\s+(\d+)\s+days",
    re.IGNORECASE,
)


def _as_rows(data: Any) -> list[dict[str, Any]]:
    if data is None:
        return []
    if isinstance(data, Mapping):
        return [dict(data)]
    return [dict(row) for row in data]


def _safe_json(value: Any) -> Any:
    if isinstance(value, Decimal):
        # Preserve precision for demand and EOQ. Cost fields are quantized to
        # cents before they reach this serializer.
        return format(value, "f")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(k): _safe_json(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_safe_json(v) for v in value]
    return value


class InventoryService:
    """Thin RPC client plus pure, auditable inventory calculations.

    Construct with ``from_env`` in a trusted Python process. Never pass this
    client or its key into a model/tool argument. Scheduled receipts are read
    through the narrow ``inventory_api.read_scheduled_receipts`` RPC; tests may
    inject a trusted receipt provider instead.
    """

    def __init__(
        self,
        client: Any,
        *,
        receipt_provider: Callable[[str], Sequence[Receipt | Mapping[str, Any]]] | None = None,
    ) -> None:
        self._client = client
        self._receipt_provider = receipt_provider

    @classmethod
    def from_env(cls) -> "InventoryService":
        """Build a client from environment variables or Colab Secrets."""
        url = os.environ.get("SUPABASE_URL")
        key = os.environ.get("SUPABASE_KEY")
        if not url or not key:
            try:
                from google.colab import userdata  # type: ignore[import-not-found]
            except ImportError:
                userdata = None
            if userdata is not None:
                url = url or userdata.get("SUPABASE_URL")
                key = key or userdata.get("SUPABASE_KEY")
        if not url or not key:
            raise RuntimeError("Set SUPABASE_URL and SUPABASE_KEY in the environment or Colab Secrets")
        from supabase import create_client

        return cls(create_client(url, key))

    def _rpc(self, name: str, params: Mapping[str, Any] | None = None) -> Any:
        response = self._client.schema("inventory_api").rpc(name, dict(params or {})).execute()
        return response.data

    def list_inventory(self) -> list[dict[str, Any]]:
        return _as_rows(self._rpc("read_inventory"))

    def get_sales_history(self, sku: str, days: int = 90) -> list[dict[str, Any]]:
        if not sku.strip() or not 1 <= days <= 180:
            raise InventoryError("sku is required and days must be between 1 and 180")
        return _as_rows(self._rpc("read_sales_history", {"p_sku": sku, "p_days": days}))

    def get_supplier_options(
        self, sku: str, *, scenario: str | None = None,
        supplier_id: str | None = None, lead_time_override: int | None = None,
    ) -> list[dict[str, Any]]:
        if not sku.strip():
            raise InventoryError("sku is required")
        rows = _as_rows(self._rpc("read_supplier_options", {"p_sku": sku}))
        for row in rows:
            breaks = row.get("price_breaks") or []
            if isinstance(breaks, str):
                breaks = json.loads(breaks)
            row["price_breaks"] = sorted(breaks, key=lambda b: int(b["minimum_units"]))
        if lead_time_override is not None:
            if scenario not in SCENARIOS or not supplier_id:
                raise InventoryError("a valid scenario and supplier_id are required with lead_time_override")
            option = next((row for row in rows if str(row["supplier_id"]) == supplier_id), None)
            if option is None:
                raise InventoryError("supplier_id does not offer this SKU")
            messages = self.get_supplier_messages(scenario)
            effective, evidence = self._lead_days(option, messages, scenario, sku=sku)
            if effective != lead_time_override or effective == int(option["lead_days"]):
                raise InventoryError("lead_time_override must match a supplier delay message for this SKU")
            # Keep lead_days as the database master value; expose the evidenced
            # scenario value separately so message text cannot mutate catalog data.
            option["lead_time_override"] = effective
            option["lead_time_evidence"] = evidence
        return rows

    def get_supplier_messages(self, scenario: Scenario) -> list[dict[str, Any]]:
        self._validate_scenario(scenario)
        return _as_rows(self._rpc("read_supplier_messages", {"p_scenario": scenario}))

    def _get_state(self) -> dict[str, Any]:
        rows = _as_rows(self._rpc("read_demo_state"))
        if not rows:
            raise InventoryError("demo state is not initialized")
        return rows[0]

    def _get_item(self, sku: str) -> dict[str, Any]:
        for item in self.list_inventory():
            if item["sku"] == sku:
                return item
        raise InventoryError(f"unknown or inactive SKU: {sku}")

    def _demand(
        self, sku: str, *, exclude_sales_ids: Sequence[str] = (), days: int = 90
    ) -> dict[str, Any]:
        state = self._get_state()
        # The simulated date is today before today's sales; estimate from the
        # last fully completed day instead.
        end = date.fromisoformat(str(state["simulated_date"])[:10]) - timedelta(days=1)
        rows = self.get_sales_history(sku, days)
        return average_daily_demand(rows, end_date=end, days=days,
                                    exclude_sales_ids=exclude_sales_ids)

    def estimate_demand(self, sku: str, exclude_sales_ids: Sequence[str] = ()) -> dict[str, Any]:
        result = self._demand(sku, exclude_sales_ids=exclude_sales_ids, days=90)
        return {k: _safe_json(v) for k, v in result.items()}

    def calculate_eoq(
        self, sku: str, supplier_id: str, exclude_sales_ids: Sequence[str] = ()
    ) -> dict[str, Any]:
        demand = self._demand(sku, exclude_sales_ids=exclude_sales_ids)
        option = self._find_option(sku, supplier_id)
        price = money(option["price_breaks"][0]["unit_price"]).quantize(Decimal("0.01"))
        fee = money(option["ordering_fee"]) + money(option["shipping_fee"])
        ordering_cost = fee if fee > 0 else DEFAULT_ORDERING_COST
        holding_rate = DEFAULT_HOLDING_RATE
        annual_holding_cost = price * holding_rate
        raw = eoq_quantity(demand["annual_demand"], ordering_cost, annual_holding_cost)
        rounded = int(raw.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        pack = int(option["pack_size"])
        moq = int(option["moq_units"])
        if money(demand["annual_demand"]) == 0:
            return _safe_json({
                "sku": sku, "supplier_id": supplier_id, "annual_demand": Decimal("0"),
                "excluded_sales_ids": list(demand["excluded_sales_ids"]),
                "ordering_cost_S": ordering_cost.quantize(Decimal("0.01")),
                "unit_price_for_H": price,
                "holding_rate": holding_rate,
                "annual_holding_cost_H": annual_holding_cost.quantize(Decimal("0.01")),
                "raw_eoq": Decimal("0"), "rounded_eoq": 0, "pack_size": pack,
                "moq_units": moq, "candidate_quantities": [], "selected_candidate": None,
                "assumptions": ["Zero demand returns zero EOQ and does not recommend a replenishment order."],
            })
        candidates = self._eoq_candidates(rounded, option)
        scored: list[dict[str, Any]] = []
        annual_demand = money(demand["annual_demand"])
        for qty in candidates:
            unit_price = self._price_at(option, qty)
            merchandise = unit_price * qty
            ship = money(option["shipping_fee"])
            threshold = money(option["free_shipping_threshold"])
            if threshold > 0 and merchandise >= threshold:
                ship = Decimal("0")
            order_cost = money(option["ordering_fee"]) + ship
            order_count = (annual_demand / qty).to_integral_value(rounding="ROUND_CEILING")
            purchase = annual_demand * unit_price
            ordering = order_count * order_cost
            carrying = Decimal(qty) / 2 * unit_price * holding_rate
            scored.append({"quantity_units": qty, "unit_price": unit_price.quantize(Decimal("0.01")),
                           "annual_cost": (purchase + ordering + carrying).quantize(Decimal("0.01"))})
        best = min(scored, key=lambda x: (x["annual_cost"], x["quantity_units"])) if scored else None
        return _safe_json({
            "sku": sku, "supplier_id": supplier_id,
            "annual_demand": annual_demand,
            "excluded_sales_ids": list(demand["excluded_sales_ids"]),
            "ordering_cost_S": ordering_cost.quantize(Decimal("0.01")),
            "unit_price_for_H": price, "holding_rate": holding_rate,
            "annual_holding_cost_H": annual_holding_cost.quantize(Decimal("0.01")),
            "raw_eoq": raw, "rounded_eoq": rounded,
            "pack_size": pack, "moq_units": moq,
            "candidate_quantities": scored,
            "selected_candidate": best,
            "assumptions": [
                "90-day mean is annualized by 365.",
                "Holding rate is 25% annually (exercise assumption).",
                "When supplier terms specify no order fee or shipping cost, EOQ uses S=$10 (exercise assumption).",
                "Candidate scoring includes all-unit discounts and one order's shipping eligibility.",
            ],
        })

    def reorder_point(self, sku: str, supplier_id: str) -> dict[str, Any]:
        item = self._get_item(sku)
        offer = self._find_option(sku, supplier_id)
        demand = self._demand(sku)
        lead = int(offer["lead_days"])
        rop = calculate_reorder_point(demand["daily_demand"], lead, int(item["safety_stock_units"]))
        state = self._get_state()
        today = date.fromisoformat(str(state["simulated_date"])[:10])
        receipts = self._scheduled_receipts(sku, int(item["on_order_units"]))
        arrived = sum(receipt.quantity for receipt in receipts if receipt.due_on <= today)
        position = int(item["on_hand_units"]) + arrived
        arrival_date = today + timedelta(days=lead)
        if any(today < receipt.due_on <= arrival_date for receipt in receipts):
            receipt_map: dict[date, int] = {}
            for receipt in receipts:
                if today <= receipt.due_on <= arrival_date:
                    receipt_map[receipt.due_on] = receipt_map.get(receipt.due_on, 0) + receipt.quantity
            projected = Decimal(int(item["on_hand_units"]))
            daily_demand = money(demand["daily_demand"])
            for offset in range(lead):
                current = today + timedelta(days=offset)
                projected += receipt_map.get(current, 0)
                projected -= daily_demand
            projected += receipt_map.get(arrival_date, 0)
            reorder_required = projected <= int(item["safety_stock_units"])
        else:
            reorder_required = position <= rop
        return {"sku": sku, "supplier_id": supplier_id,
                "daily_demand": format(money(demand["daily_demand"]), "f"),
                "lead_days": lead, "safety_stock_units": item["safety_stock_units"],
                "reorder_point_units": rop, "inventory_position_units": position,
                "reorder_required": reorder_required}

    def predict_stockout(self, sku: str) -> dict[str, Any]:
        item = self._get_item(sku)
        state = self._get_state()
        start = date.fromisoformat(str(state["simulated_date"])[:10])
        demand = self._demand(sku)
        receipts = self._scheduled_receipts(sku, int(item["on_order_units"]))
        projection = project_stockout(on_hand=int(item["on_hand_units"]),
                                      daily_demand=demand["daily_demand"],
                                      start_date=start, receipts=receipts, horizon_days=366)
        gap = False
        if projection["stockout_date"]:
            stockout = date.fromisoformat(projection["stockout_date"])
            gap = any(stockout < r.due_on for r in receipts if r.quantity > 0)
        projection.update({"sku": sku, "inventory_position_units": int(item["on_hand_units"]) + int(item["on_order_units"]),
                           "scheduled_receipts": [{"due_on": r.due_on.isoformat(), "quantity_units": r.quantity} for r in receipts],
                           "inevitable_delivery_gap": gap,
                           "daily_demand": format(money(demand["daily_demand"]), "f")})
        return projection

    def _scheduled_receipts(self, sku: str, on_order_units: int) -> list[Receipt]:
        if self._receipt_provider is not None:
            rows = self._receipt_provider(sku)
            source = "Receipt provider"
        elif on_order_units == 0:
            return []
        else:
            rows = _as_rows(self._rpc("read_scheduled_receipts", {"p_sku": sku}))
            source = "read_scheduled_receipts RPC"

        receipts: list[Receipt] = []
        for row in rows:
            if isinstance(row, Receipt):
                receipt = row
            else:
                quantity = row.get("quantity_units")
                if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
                    raise InventoryError("Scheduled receipt quantity_units must be a positive integer")
                try:
                    due_on = date.fromisoformat(str(row["due_on"])[:10])
                except (KeyError, TypeError, ValueError) as exc:
                    raise InventoryError("Scheduled receipt due_on must be an ISO date") from exc
                receipt = Receipt(due_on, quantity)
            if receipt.quantity <= 0:
                raise InventoryError("Scheduled receipt quantity must be positive")
            receipts.append(receipt)

        received_units = sum(r.quantity for r in receipts)
        if received_units != on_order_units:
            raise InventoryError(
                f"{source} returned {received_units} units for {sku}; "
                f"Stage 1 reports {on_order_units} sent units on order"
            )
        return receipts

    def order_total_cost(self, supplier_id: str, lines: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        if not lines:
            raise InventoryError("at least one line is required")
        options_by_sku = {str(line["sku"]): self._find_option(str(line["sku"]), supplier_id) for line in lines}
        supplier = options_by_sku[str(lines[0]["sku"])]
        # Supplier-level terms are repeated consistently across each offer.
        cost = calculate_basket_cost(lines, options_by_sku, supplier)
        return _safe_json({"supplier_id": supplier_id, **cost})

    def plan_orders(self, scenario: str) -> dict[str, Any]:
        self._validate_scenario(scenario)
        # Read existing scenario orders before planning follow-up turns.
        existing_orders = _as_rows(self._rpc("read_purchase_orders", {"p_scenario": scenario}))
        state = self._get_state()
        today = date.fromisoformat(str(state["simulated_date"])[:10])
        deadline = date.fromisoformat(str(state["deadline"])[:10])
        days_to_deadline = max(0, (deadline - today).days)
        inventory = {row["sku"]: row for row in self.list_inventory()}
        messages = self.get_supplier_messages(scenario)
        allowed = SCENARIO_SKUS[scenario]
        skus = sorted(allowed if allowed is not None else inventory.keys())
        planned: dict[str, list[dict[str, Any]]] = {}
        evidence: list[dict[str, Any]] = []
        remaining_budget = money(state["shared_budget"]) - money(state.get("budget_reserved", 0))
        cap_reserved: dict[str, int] = {}
        requested_quantities: dict[str, int] = {}
        # Planning may shrink a basket by many packs. Keep the supplier offers
        # read for each SKU so each repricing step remains local instead of
        # issuing repeated PostgREST reads inside the budget loop.
        options_by_sku: dict[str, list[dict[str, Any]]] = {}

        def option_for(sku: str, supplier_id: str) -> dict[str, Any]:
            for offer in options_by_sku.get(sku, []):
                if str(offer["supplier_id"]) == supplier_id:
                    return offer
            raise InventoryError(f"supplier {supplier_id!r} does not offer {sku}")

        def planned_order_cost(supplier_id: str, lines: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
            offers = {str(line["sku"]): option_for(str(line["sku"]), supplier_id) for line in lines}
            return _safe_json({"supplier_id": supplier_id,
                               **calculate_basket_cost(lines, offers, offers[str(lines[0]["sku"])])})

        for sku in skus:
            item = inventory.get(sku)
            if not item:
                continue
            exclusions: list[str] = []
            if scenario == "anomaly" and sku == "PEN-BLU":
                exclusions = [str(r["sales_date"]) for r in self.get_sales_history(sku, 90)
                              if "one-off" in str(r.get("annotation") or "").lower()]
            demand = self._demand(sku, exclude_sales_ids=exclusions)
            receipts = self._scheduled_receipts(sku, int(item["on_order_units"]))
            arrived = sum(receipt.quantity for receipt in receipts
                          if receipt.due_on <= today)
            available = int(item["on_hand_units"]) + arrived
            choices: list[tuple[tuple[int, int, Decimal, str], dict[str, Any]]] = []
            options_by_sku[sku] = self.get_supplier_options(sku)
            for option in options_by_sku[sku]:
                lead, source = self._lead_days(option, messages, scenario, sku=sku)
                target = money(demand["daily_demand"]) * Decimal(lead + days_to_deadline)
                target += Decimal(int(item["safety_stock_units"]))
                deadline_receipts = sum(receipt.quantity for receipt in receipts
                                        if receipt.due_on <= deadline)
                total_needed = max(0, ceil_int(target)
                                   - int(item["on_hand_units"]) - deadline_receipts)
                arrival_date = today + timedelta(days=lead)
                projected = Decimal(int(item["on_hand_units"]))
                coverage_needed = 0
                daily_demand = money(demand["daily_demand"])
                for offset in range(days_to_deadline + 1):
                    current = today + timedelta(days=offset)
                    projected += sum(receipt.quantity for receipt in receipts
                                     if receipt.due_on == current)
                    projected -= daily_demand
                    if current >= arrival_date:
                        coverage_needed = max(coverage_needed, max(0, ceil_int(-projected)))
                needed = max(total_needed, coverage_needed)
                if needed == 0:
                    continue
                qty = feasible_quantity(needed, pack_size=int(option["pack_size"]),
                                        moq_units=int(option["moq_units"]))
                cap_left = int(item["cumulative_cap_units"]) - cap_reserved.get(sku, 0)
                qty = feasible_quantity(qty, pack_size=int(option["pack_size"]),
                                        moq_units=int(option["moq_units"]), cap_remaining=cap_left)
                if qty == 0:
                    continue
                # Respect supplier minimum by increasing packs if needed.
                minimum = money(option["minimum_merchandise"])
                while qty > 0 and self._price_at(option, qty) * qty < minimum:
                    qty += int(option["pack_size"])
                    if qty > cap_left:
                        qty = 0
                if qty == 0:
                    continue
                line = {"sku": sku, "quantity_units": qty}
                try:
                    cost = planned_order_cost(str(option["supplier_id"]), [line])
                except InventoryError:
                    continue
                stock_days = 366 if money(demand["daily_demand"]) == 0 else int(Decimal(available) / money(demand["daily_demand"]))
                late = int(lead > stock_days)
                score = (late, lead, money(cost["order_total"]), str(option["supplier_id"]))
                choices.append((score, {"option": option, "line": line, "lead": lead,
                                        "lead_evidence": source, "cost": cost, "stock_days": stock_days,
                                        "needed": needed}))
            if not choices:
                evidence.append({"sku": sku, "status": "no_feasible_supplier_or_no_reorder_need"})
                continue
            _, chosen = min(choices, key=lambda x: x[0])
            supplier_id = str(chosen["option"]["supplier_id"])
            planned.setdefault(supplier_id, []).append(chosen["line"])
            cap_reserved[sku] = chosen["line"]["quantity_units"]
            requested_quantities[sku] = chosen["needed"]
            evidence.append({"sku": sku, "supplier_id": supplier_id,
                             "quantity_units": chosen["line"]["quantity_units"],
                             "lead_days": chosen["lead"], "lead_evidence": chosen["lead_evidence"],
                             "days_of_stock": chosen["stock_days"],
                             "delivery_gap": chosen["lead"] > chosen["stock_days"],
                             "excluded_sales_ids": exclusions})

        # Reprice grouped orders once, then shrink the least urgent lines by packs
        # until they fit the single shared remaining budget.
        def grouped_costs() -> tuple[dict[str, dict[str, Any]], Decimal]:
            costs: dict[str, dict[str, Any]] = {}
            total = Decimal("0")
            for supplier_id, lines in planned.items():
                costs[supplier_id] = planned_order_cost(supplier_id, lines)
                total += money(costs[supplier_id]["order_total"])
            return costs, total

        costs, total = grouped_costs()
        while total > remaining_budget:
            reducible: list[tuple[int, str, dict[str, Any]]] = []
            for supplier_id, lines in planned.items():
                for line in lines:
                    row = next(e for e in evidence if e.get("sku") == line["sku"])
                    reducible.append((int(row.get("days_of_stock", 0)), supplier_id, line))
            if not reducible:
                break
            # Reduce the least urgent line first (largest days-of-stock value).
            _, supplier_id, line = max(reducible, key=lambda x: (x[0], x[2]["sku"]))
            option = option_for(str(line["sku"]), supplier_id)
            new_qty = int(line["quantity_units"]) - int(option["pack_size"])
            if new_qty < int(option["moq_units"]):
                planned[supplier_id].remove(line)
                if not planned[supplier_id]:
                    del planned[supplier_id]
                next(e for e in evidence if e.get("sku") == line["sku"])["status"] = "omitted_to_fit_budget"
            else:
                line["quantity_units"] = new_qty
            try:
                costs, total = grouped_costs()
            except InventoryError:
                total = remaining_budget + Decimal("0.01")
        costs, total = grouped_costs() if planned else ({}, Decimal("0"))
        final_lines = {line["sku"]: line for lines in planned.values() for line in lines}
        warnings: list[dict[str, Any]] = []
        for row in evidence:
            final = final_lines.get(row["sku"])
            if final:
                row["quantity_units"] = final["quantity_units"]
                row["status"] = "included"
                requested = requested_quantities.get(row["sku"], final["quantity_units"])
                if final["quantity_units"] < requested:
                    warning = {
                        "sku": row["sku"],
                        "type": "budget_limited_quantity",
                        "requested_units": requested,
                        "planned_units": final["quantity_units"],
                        "message": "The planned quantity is below the calculated deadline coverage need because of the remaining budget.",
                    }
                    row["warning"] = warning["message"]
                    warnings.append(warning)
            elif row.get("status") != "no_feasible_supplier_or_no_reorder_need":
                row["status"] = row.get("status", "omitted_to_fit_budget")
                requested = requested_quantities.get(row["sku"], 0)
                if requested:
                    warning = {
                        "sku": row["sku"],
                        "type": "budget_limited_quantity",
                        "requested_units": requested,
                        "planned_units": 0,
                        "message": "No feasible quantity could be included within the remaining budget.",
                    }
                    row["warning"] = warning["message"]
                    warnings.append(warning)
        return _safe_json({"scenario": scenario, "planning_date": today,
                           "deadline": deadline, "remaining_budget": remaining_budget,
                           "existing_orders": existing_orders,
                           "heuristic_total": total, "orders_by_supplier": planned,
                           "order_costs": costs, "evidence": evidence, "warnings": warnings,
                           "method": "Urgency-first heuristic; ranks projected stockouts, evaluates lead time and delivered supplier costs, groups each supplier into one order, and reduces least-urgent quantities by full packs to fit budget. Not a global optimum.",
                           "planning_limits": [
                               "Stage 1's read_inventory RPC provides current on-order totals but not cumulative ordered line quantities; the draft-order RPC remains authoritative for cross-order SKU caps.",
                               "When sent units exist, per-SKU due receipts require a trusted receipt provider because Stage 1's purchase-order RPC omits line quantities.",
                           ],
                           "delivery_gaps": [e for e in evidence if e.get("delivery_gap")]})

    def create_purchase_order(
        self, scenario: str, supplier_id: str, lines: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any]:
        self._validate_scenario(scenario)
        if not lines:
            raise InventoryError("at least one line is required")
        existing_orders = _as_rows(self._rpc("read_purchase_orders", {"p_scenario": scenario}))
        normalized: list[dict[str, Any]] = []
        seen: set[str] = set()
        for line in lines:
            sku = str(line["sku"])
            qty = validate_quantity(line["quantity_units"])
            if sku in seen:
                raise InventoryError(f"duplicate SKU line: {sku}")
            seen.add(sku)
            normalized.append({"sku": sku, "quantity_units": qty})
        # Stable per scenario/supplier/run (run_id is enforced by Stage 1). The
        # database rejects a changed payload under this key, preventing retries
        # from bypassing conflicts/caps by splitting an order with a fresh key.
        key = f"{scenario}:{supplier_id}"
        result = self._rpc("create_order_draft", {
            "p_scenario": scenario,
            "p_supplier_id": supplier_id,
            "p_idempotency_key": key,
            "p_lines": normalized,
        })
        if isinstance(result, Mapping):
            return {**dict(result), "existing_orders": existing_orders}
        return {"result": result, "existing_orders": existing_orders}

    def send_purchase_order(self, order_id: str) -> dict[str, Any]:
        try:
            normalized = str(uuid.UUID(order_id))
        except (ValueError, AttributeError) as exc:
            raise InventoryError("order_id must be a UUID") from exc
        result = self._rpc("send_simulated_order", {"p_order_id": normalized})
        return dict(result) if isinstance(result, Mapping) else result

    def cancel_purchase_order(
        self, order_id: str, *, user_authorized: bool = False,
        scenario: str | None = None, message_id: str | None = None,
    ) -> dict[str, Any]:
        if not user_authorized:
            raise InventoryError("an explicit user cancellation request in the current message is required")
        try:
            normalized = str(uuid.UUID(order_id))
        except (ValueError, AttributeError) as exc:
            raise InventoryError("order_id must be a UUID") from exc
        if scenario not in SCENARIOS or not message_id:
            raise InventoryError("scenario and delay message_id are required to validate the order")

        messages = self.get_supplier_messages(scenario)
        message = next((row for row in messages
                        if str(row.get("message_id", "")) == message_id), None)
        if message is None:
            raise InventoryError("delay message was not found in the requested scenario")
        if message_id == "msg-disruption-north" and scenario == "disruption":
            evidence_sku = "PAPER-A4"
        else:
            delay_match = _RANDOM_DELAY.search(str(message.get("message_body", "")))
            evidence_sku = delay_match.group(1) if delay_match else None
        if not evidence_sku:
            raise InventoryError("message does not contain a validated SKU-specific delay")
        order_lines = _as_rows(self._rpc(
            "read_order_cancellation_details", {
                "p_order_id": normalized, "p_scenario": scenario,
                "p_message_id": message_id,
            }
        ))
        if not order_lines:
            raise InventoryError("order or delay message was not found in the active run and scenario")
        order = order_lines[0]
        if order.get("status") != "sent":
            raise InventoryError("only a sent order can be cancelled")
        if order.get("scenario") != scenario:
            raise InventoryError("delay message scenario does not match the order scenario")
        if order.get("supplier_id") != order.get("message_supplier_id"):
            raise InventoryError("delay message supplier does not match the order supplier")
        if not any(row.get("sku") == evidence_sku for row in order_lines):
            raise InventoryError("delay message SKU does not match the order contents")
        option = next((row for row in self.get_supplier_options(evidence_sku)
                       if row.get("supplier_id") == order.get("supplier_id")), None)
        if option is None or option.get("supplier_name") != message.get("supplier_name"):
            raise InventoryError("delay message supplier does not offer the stated SKU")
        lead_days, _evidence = self._lead_days(option, [message], scenario, sku=evidence_sku)
        if lead_days == int(option["lead_days"]):
            raise InventoryError("message does not contain a valid delay for the stated supplier and SKU")

        result = self._rpc("cancel_simulated_order", {"p_order_id": normalized})
        return dict(result) if isinstance(result, Mapping) else result

    def log_decision(
        self, scenario: str, evidence: Mapping[str, Any], rationale: str,
        order_ids: Sequence[str] = (),
    ) -> str:
        self._validate_scenario(scenario)
        if not isinstance(evidence, Mapping):
            raise InventoryError("evidence must be an object")
        ids = [str(uuid.UUID(order_id)) for order_id in order_ids]
        result = self._rpc("log_agent_decision", {
            "p_scenario": scenario, "p_evidence": dict(evidence),
            "p_rationale": rationale, "p_order_ids": ids,
        })
        return str(result)

    def _find_option(self, sku: str, supplier_id: str) -> dict[str, Any]:
        for option in self.get_supplier_options(sku):
            if option["supplier_id"] == supplier_id:
                return option
        raise InventoryError(f"supplier {supplier_id!r} does not offer {sku}")

    @staticmethod
    def _price_at(option: Mapping[str, Any], quantity: int) -> Decimal:
        from .domain import price_at_quantity

        return price_at_quantity(option["price_breaks"], quantity)

    @staticmethod
    def _eoq_candidates(rounded_eoq: int, option: Mapping[str, Any]) -> list[int]:
        pack, moq = int(option["pack_size"]), int(option["moq_units"])
        candidates: set[int] = set()

        def add(target: int) -> None:
            qty = feasible_quantity(max(target, 1), pack_size=pack, moq_units=moq)
            if qty:
                candidates.add(qty)

        add(rounded_eoq)
        add(round_pack(max(rounded_eoq, moq), pack, upward=False))
        add(round_pack(max(rounded_eoq, moq), pack, upward=True))
        for price_break in option["price_breaks"]:
            add(int(price_break["minimum_units"]))
        minimum = money(option["minimum_merchandise"])
        threshold = money(option["free_shipping_threshold"])
        for price_break in option["price_breaks"]:
            price = money(price_break["unit_price"])
            if price <= 0:
                continue
            if minimum > 0:
                add(ceil_int(minimum / price))
            if threshold > 0:
                add(ceil_int(threshold / price))
        return sorted(candidates)

    @staticmethod
    def _validate_scenario(scenario: str) -> None:
        if scenario not in SCENARIOS:
            raise InventoryError(f"scenario must be one of: {', '.join(sorted(SCENARIOS))}")

    @staticmethod
    def _lead_days(
        option: Mapping[str, Any], messages: Sequence[Mapping[str, Any]],
        scenario: str, *, sku: str | None = None,
    ) -> tuple[int, str]:
        base = int(option["lead_days"])
        if scenario not in SCENARIOS:
            return base, "supplier master data"
        for message in messages:
            message_id = str(message.get("message_id", ""))
            if (message_id == "msg-disruption-north"
                    and option["supplier_id"] == "north"
                    and sku == "PAPER-A4"):
                match = _LEAD_DELAY.search(str(message.get("message_body", "")))
                if match and int(match.group(1)) == base:
                    return int(match.group(2)), f"{message_id}: explicit supplier-reported delay"
            if not message_id.startswith("msg-random-"):
                continue
            # The database read RPC supplies the supplier display name. Match it
            # to the already returned offer and require the structured SKU/lead
            # fields generated by the trusted migration, never arbitrary text.
            if message.get("supplier_name") != option.get("supplier_name"):
                continue
            match = _RANDOM_DELAY.search(str(message.get("message_body", "")))
            if (match and (sku is None or match.group(1) == sku)
                    and int(match.group(2)) == base):
                return int(match.group(3)), f"{message_id}: supplier delay evidence for {match.group(1)}"
        return base, "supplier master data"
