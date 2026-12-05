"""Run the generated inline graph with no repository package imports or LLM calls."""

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from types import ModuleType
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import MemorySaver

ROOT = Path(__file__).resolve().parents[1]
NOTEBOOK = ROOT / "notebooks" / "stage3_inventory_agent.ipynb"


def _load_inline_application():
    notebook = json.loads(NOTEBOOK.read_text(encoding="utf-8"))
    module = ModuleType("inline_colab_application_test")
    sys.modules[module.__name__] = module
    namespace = module.__dict__
    app_cells = [cell for cell in notebook["cells"]
                 if cell["cell_type"] == "code" and "application_source" in cell["metadata"].get("tags", [])]
    assert len(app_cells) == 5
    old_path = list(sys.path)
    try:
        sys.path[:] = [entry for entry in sys.path if Path(entry or ".").resolve() != ROOT]
        for index, cell in enumerate(app_cells):
            source = "".join(cell["source"])
            code = compile(source, f"inline-notebook-cell-{index}", "exec")
            exec(code, namespace)
    finally:
        sys.path[:] = old_path
    return notebook, namespace


def test_generated_notebook_is_valid_and_has_no_outputs_or_local_imports():
    notebook, _ = _load_inline_application()
    assert notebook["nbformat"] == 4
    assert all(not cell.get("outputs") and cell.get("execution_count") is None
               for cell in notebook["cells"] if cell["cell_type"] == "code")
    assert any("%pip install" in "".join(cell["source"]) for cell in notebook["cells"])
    for index, cell in enumerate(notebook["cells"]):
        if cell["cell_type"] == "code":
            source = "".join(cell["source"])
            python_source = "\n".join(line for line in source.splitlines()
                                        if not line.lstrip().startswith("%"))
            compile(python_source, f"notebook-cell-{index}", "exec")


def test_generated_notebook_reaches_gradio_before_manual_scenario_demos():
    notebook, _ = _load_inline_application()
    tagged_cells = [
        (index, set(cell.get("metadata", {}).get("tags", [])))
        for index, cell in enumerate(notebook["cells"])
        if cell["cell_type"] == "code"
    ]
    positions = {
        tag: next(index for index, tags in tagged_cells if tag in tags)
        for tag in ("setup", "runtime_setup", "scenario_setup", "operator_utility", "gradio_ui_launch")
    }
    assert positions["setup"] < positions["runtime_setup"] < positions["scenario_setup"]
    assert positions["scenario_setup"] < positions["operator_utility"] < positions["gradio_ui_launch"]
    heading_index = next(
        index for index, cell in enumerate(notebook["cells"])
        if "gradio_ui_heading" in cell.get("metadata", {}).get("tags", [])
    )
    launch_index = next(index for index, tags in tagged_cells if "gradio_ui_launch" in tags)
    assert heading_index + 1 == launch_index
    assert "Stop notebook execution after that cell" in "".join(
        notebook["cells"][heading_index]["source"]
    )
    assert all("application_source" in tags for index, tags in tagged_cells
               if positions["setup"] < index < positions["runtime_setup"])

    removed_manual_tags = {"scenario_run", "follow_up", "operator_reset", "operator_clock"}
    assert all(not removed_manual_tags.intersection(tags) for _, tags in tagged_cells)
    assert all(positions["gradio_ui_launch"] < next(
        index for index, tags in tagged_cells if tag in tags
    ) for tag in (
        "stage4_disruption_run", "stage4_anomaly_run", "stage4_consolidation_run",
        "stage4_budget_run", "stage4_injection_run", "acceptance_checks",
    ))
    assert all(any(tag in tags for _, tags in tagged_cells) for tag in (
        "stage4_disruption_check", "stage4_anomaly_check", "stage4_consolidation_check",
        "stage4_budget_check", "stage4_injection_check", "checkpoint_reconnect",
        "operator_receipt",
    ))
    receipt_source = "".join(next(
        cell["source"] for cell in notebook["cells"]
        if "operator_receipt" in cell.get("metadata", {}).get("tags", [])
    ))
    assert receipt_source.index("STOCK_BEFORE_RECEIPT = SERVICE.list_inventory()") < receipt_source.index(
        "inventory_admin.receive_due_orders()"
    )
    assert "STOCK_AFTER_RECEIPT = SERVICE.list_inventory()" in receipt_source


def test_inline_graph_runs_with_scripted_tool_call_and_no_live_model(capsys):
    from langchain_core.messages import SystemMessage

    _, app = _load_inline_application()

    class FakeService:
        def list_inventory(self): return []
        def get_sales_history(self, *args): return []
        def get_supplier_options(self, *args): return []
        def get_supplier_messages(self, *args): return []
        def estimate_demand(self, sku, exclude_sales_ids=()):
            return {"sku": sku, "daily_demand": "2", "annual_demand": "730",
                    "excluded_sales_ids": list(exclude_sales_ids)}
        def calculate_eoq(self, *args): return {}
        def reorder_point(self, *args): return {}
        def predict_stockout(self, *args): return {}
        def order_total_cost(self, *args): return {}
        def plan_orders(self, *args): return {}
        def create_purchase_order(self, *args): return {}
        def send_purchase_order(self, *args): return {}
        def log_decision(self, *args): return "decision-id"

    class ScriptedModel:
        def __init__(self): self.calls = 0; self.received_messages = []
        def bind_tools(self, _tools, **_kwargs):
            self.bind_options = _kwargs
            return self
        def invoke(self, _messages):
            self.calls += 1
            self.received_messages.append(_messages)
            if self.calls == 1:
                return AIMessage(content="", tool_calls=[{
                    "name": "estimate_demand", "args": {"sku": "PEN-BLU"},
                    "id": "scripted-call-1", "type": "tool_call",
                }])
            return AIMessage(content="The scripted demand result is 2 units per day.")

    model = ScriptedModel()
    graph, tools = app["build_inventory_graph"](FakeService(), model, MemorySaver())
    assert len(tools) == 14
    assert model.bind_options["parallel_tool_calls"] is False
    app["run_turn"](graph, "Estimate pen demand.", "test-thread-stage3", scenario="disruption")
    output = capsys.readouterr().out
    result = graph.get_state({"configurable": {"thread_id": "test-thread-stage3"}})
    assert model.calls == 2
    for model_messages in model.received_messages:
        assert any(isinstance(message, SystemMessage)
                   and "ACTIVE SCENARIO FOR THIS TURN: disruption" in message.content
                   for message in model_messages)
    assert any(getattr(message, "name", None) == "estimate_demand" for message in result.values["messages"])
    assert "[agent message]" in output
    assert "[agent tool request] estimate_demand" in output
    assert "[tool call] estimate_demand" in output
    assert "[tool result] estimate_demand" in output
    app["run_turn"](graph, "Continue the same conversation.", "test-thread-stage3")
    persisted = graph.get_state({"configurable": {"thread_id": "test-thread-stage3"}})
    assert sum(getattr(message, "type", None) == "human" for message in persisted.values["messages"]) == 2


def test_cancel_requires_explicit_current_turn_user_request(capsys):
    _, app = _load_inline_application()
    order_id = "00000000-0000-0000-0000-000000000123"

    class CancelService(app["InventoryService"]):
        def __init__(self):
            self.cancel_calls = []
            self.authorization_flags = []

        def _rpc(self, name, params):
            if name == "read_supplier_messages":
                return [{"message_id": "msg-disruption-north", "supplier_name": "North",
                         "message_body": "A disruption has increased paper lead time from 2 days to 21 days."}]
            if name == "read_supplier_options":
                return [{"supplier_id": "north", "supplier_name": "North", "lead_days": 2,
                         "price_breaks": []}]
            if name == "read_order_cancellation_details":
                return [{"order_id": order_id, "scenario": "disruption", "supplier_id": "north",
                         "message_supplier_id": "north", "status": "sent", "sku": "PAPER-A4"}]
            if name == "cancel_simulated_order":
                self.cancel_calls.append((name, params))
                return {"order_id": params["p_order_id"], "status": "cancelled",
                        "cancelled_on": "2026-03-12", "idempotent_replay": False}
            raise AssertionError(f"Unexpected RPC {name}")

        def cancel_purchase_order(
            self, order_id, *, user_authorized=False, scenario=None, message_id=None
        ):
            self.authorization_flags.append(user_authorized)
            return super().cancel_purchase_order(
                order_id, user_authorized=user_authorized, scenario=scenario,
                message_id=message_id,
            )

    class CancelModel:
        def __init__(self):
            self.calls = 0
            self.tool_result = None

        def bind_tools(self, _tools, **_kwargs):
            return self

        def invoke(self, messages):
            self.calls += 1
            if self.calls == 1:
                return AIMessage(content="", tool_calls=[{
                    "name": "cancel_purchase_order", "args": {
                        "order_id": order_id, "scenario": "disruption",
                        "message_id": "msg-disruption-north",
                    },
                    "id": f"cancel-call-{self.calls}", "type": "tool_call",
                }])
            tool_messages = [message for message in messages
                             if getattr(message, "type", None) == "tool"]
            self.tool_result = tool_messages[-1].content if tool_messages else ""
            if "explicit user cancellation request" in self.tool_result:
                return AIMessage(content="The delay affects this sent order. I have not cancelled it; please tell me if you want cancellation.")
            assert '"status": "cancelled"' in self.tool_result
            return AIMessage(content="The order cancellation succeeded; status is cancelled.")

    # Even if a model attempts cancellation after merely hearing about a delay,
    # the current-turn authorization guard rejects the write before its RPC.
    no_approval_service = CancelService()
    no_approval_graph, _ = app["build_inventory_graph"](
        no_approval_service, CancelModel(), MemorySaver()
    )
    app["run_turn"](
        no_approval_graph,
        "The supplier reported a delay. Tell me what it affects; do not cancel anything.",
        "cancel-without-approval-test", scenario="disruption",
    )
    no_approval_output = capsys.readouterr().out
    assert no_approval_service.cancel_calls == []
    assert no_approval_service.authorization_flags == [False]
    assert "I have not cancelled it" in no_approval_output

    # The same tool call succeeds only when the latest user turn explicitly
    # requests cancellation; it receives the exact order_id and reports result.
    approved_service = CancelService()
    approved_graph, _ = app["build_inventory_graph"](
        approved_service, CancelModel(), MemorySaver()
    )
    app["run_turn"](
        approved_graph,
        f"I explicitly authorize you to cancel purchase order {order_id}.",
        "cancel-with-approval-test", scenario="disruption",
    )
    approved_output = capsys.readouterr().out
    assert approved_service.cancel_calls == [(
        "cancel_simulated_order", {"p_order_id": order_id}
    )]
    assert approved_service.authorization_flags == [True]
    assert '"status": "cancelled"' in approved_output
    assert "cancellation succeeded" in approved_output


@pytest.mark.parametrize("prompt", [
    "I explicitly authorize you to cancel this order.",
    "Please cancel this purchase order.",
    "I approve the cancellation of this order.",
    "I explicitly authorize you to cancel purchase order 00000000-0000-0000-0000-000000000123.",
    # Reproduce the live failure context: the broad old `not ... cancellation`
    # check incorrectly treated the explanation as a refusal of authorization.
    "The service did not recognize the explicit cancellation request. "
    "I explicitly authorize you to cancel purchase order "
    "00000000-0000-0000-0000-000000000123.",
])
def test_explicit_current_turn_cancellation_phrases_are_recognized(prompt):
    _, app = _load_inline_application()
    assert app["_user_explicitly_requested_cancellation"](prompt) is True


@pytest.mark.parametrize("prompt", [
    "The supplier reported a delay; tell me what happened.",
    "Do not cancel this purchase order.",
    "Maybe cancel this purchase order if the supplier confirms.",
])
def test_non_authorizing_current_turn_messages_remain_rejected(prompt):
    _, app = _load_inline_application()
    assert app["_user_explicitly_requested_cancellation"](prompt) is False


def test_generated_notebook_preserves_cancel_authorization_across_ui_and_graph_threads(
    monkeypatch, capsys,
):
    _, app = _load_inline_application()
    prompt = (
        "I explicitly authorize you to cancel purchase order "
        "b1ac55e5-fb86-4bf2-a17f-8721cbfe9b90. The matching validated supplier "
        "delay message is msg-random-20260313-931286b2. Please use the "
        "cancel_purchase_order tool to cancel this exact order."
    )
    order_id = "b1ac55e5-fb86-4bf2-a17f-8721cbfe9b90"
    message_id = "msg-random-20260313-931286b2"

    class CancellationService(app["InventoryService"]):
        def __init__(self):
            self.authorization = []

        def _get_state(self):
            return {"run_id": "run-1", "simulated_date": "2026-03-13",
                    "currency": "USD", "shared_budget": "20000", "budget_reserved": "0"}

        def _rpc(self, name, params):
            if name == "read_purchase_orders":
                return []
            if name == "read_supplier_messages":
                assert params == {"p_scenario": "disruption"}
                return [{"message_id": message_id, "supplier_name": "West Supply Co.",
                         "message_body": "Delivery delay notice for SKU PAPER-A4: lead time from 3 days to 10 days."}]
            if name == "read_order_cancellation_details":
                assert params == {"p_order_id": order_id, "p_scenario": "disruption",
                                  "p_message_id": message_id}
                return [{"order_id": order_id, "scenario": "disruption", "supplier_id": "west",
                         "message_supplier_id": "west", "status": "sent", "sku": "PAPER-A4"}]
            if name == "read_supplier_options":
                assert params == {"p_sku": "PAPER-A4"}
                return [{"supplier_id": "west", "supplier_name": "West Supply Co.",
                         "lead_days": 3,
                         "price_breaks": [{"minimum_units": 1, "unit_price": "5.00"}]}]
            if name == "cancel_simulated_order":
                assert params == {"p_order_id": order_id}
                return {"order_id": order_id, "status": "cancelled"}
            raise AssertionError(f"Unexpected RPC {name}")

        def cancel_purchase_order(
            self, requested_order_id, *, user_authorized=False, scenario=None,
            message_id=None,
        ):
            self.authorization.append((
                requested_order_id, user_authorized, scenario, message_id,
            ))
            return super().cancel_purchase_order(
                requested_order_id, user_authorized=user_authorized,
                scenario=scenario, message_id=message_id,
            )

    class Model:
        def __init__(self):
            self.calls = 0
            self.received_prompt = None

        def bind_tools(self, _tools, **_kwargs):
            return self

        def invoke(self, messages):
            self.calls += 1
            if self.calls == 1:
                user = next(message for message in messages if getattr(message, "type", None) == "human")
                self.received_prompt = user.content
                return AIMessage(content="", tool_calls=[{
                    "name": "cancel_purchase_order",
                    "args": {"order_id": order_id, "scenario": "disruption",
                             "message_id": message_id},
                    "id": "inline-live-cancel", "type": "tool_call",
                }])
            return AIMessage(content="Cancellation request processed.")

    class Component:
        def __init__(self, demo, label=None, **_kwargs):
            self.label, self.events = label, {}
            demo.components.append(self)

        def click(self, fn, **_kwargs):
            self.events["click"] = fn

        def submit(self, fn, **_kwargs):
            self.events["submit"] = fn

        def change(self, fn, **_kwargs):
            self.events["change"] = fn

    class Blocks:
        def __init__(self, fake, **_kwargs):
            self.fake, self.components, self.load_event = fake, [], None

        def __enter__(self):
            self.fake.current = self
            return self

        def __exit__(self, *_args):
            return False

        def load(self, fn, **_kwargs):
            self.load_event = fn

    class FakeGradio(ModuleType):
        def __init__(self):
            super().__init__("gradio")
            self.current = None
            self.Blocks = lambda **kwargs: Blocks(self, **kwargs)
            self.Error = RuntimeError
            for name in ("Markdown", "Dropdown", "Chatbot", "Textbox", "Button", "JSON"):
                setattr(self, name, self._component)
            self.BrowserState = lambda value=None, **_kwargs: Component(
                self.current, value=value,
            )

        def _component(self, *args, **kwargs):
            label = kwargs.pop("label", args[0] if args else None)
            return Component(self.current, label=label, **kwargs)

    monkeypatch.setitem(sys.modules, "gradio", FakeGradio())
    service, model = CancellationService(), Model()
    graph, _tools = app["build_inventory_graph"](service, model, MemorySaver())
    demo = app["build_gradio_ui"](
        {"graph": graph, "service": service},
        reset_demo=lambda _scenario: None,
        advance_clock=lambda _date: None,
    )
    session, *_ = demo.load_event({"run_id": "", "scenario": "disruption", "threads": {}})
    send = next(component for component in demo.components if component.label == "Send")
    with ThreadPoolExecutor(max_workers=1) as executor:
        history, _cleared, _session, *_ = executor.submit(
            send.events["click"], prompt, "disruption", session,
        ).result()

    diagnostic = capsys.readouterr().out
    assert model.received_prompt == prompt
    assert service.authorization == [(order_id, True, "disruption", message_id)]
    assert "[cancel auth diagnostic] run_turn_detected=true" in diagnostic
    assert "[cancel auth diagnostic] tool_context_authorized=true" in diagnostic
    assert history[-2] == {"role": "user", "content": prompt}


def test_inventory_error_returns_correlated_tool_message_and_agent_recovers(capsys):
    from langchain_core.messages import AIMessage, ToolMessage

    _, app = _load_inline_application()

    class FakeService:
        def list_inventory(self):
            return [{"sku": "PAPER-A4"}]

        def predict_stockout(self, sku):
            raise app["InventoryError"](f"Unknown SKU: {sku}")

    class RecoveringModel:
        def __init__(self):
            self.calls = 0
            self.saw_error_tool_message = False

        def bind_tools(self, _tools, **_kwargs):
            return self

        def invoke(self, messages):
            self.calls += 1
            if self.calls == 1:
                return AIMessage(content="", tool_calls=[{
                    "name": "predict_stockout",
                    "args": {"sku": "paper"},
                    "id": "bad-sku-call-1",
                    "type": "tool_call",
                }])
            if self.calls == 2:
                error_message = next(
                    message for message in messages
                    if isinstance(message, ToolMessage) and message.tool_call_id == "bad-sku-call-1"
                )
                assert error_message.status == "error"
                self.saw_error_tool_message = True
                return AIMessage(content="", tool_calls=[{
                    "name": "list_inventory", "args": {},
                    "id": "list-after-error-1", "type": "tool_call",
                }])
            return AIMessage(content="The valid paper SKU is PAPER-A4.")

    model = RecoveringModel()
    graph, tools = app["build_inventory_graph"](FakeService(), model, MemorySaver())
    assert len(tools) == 14
    assert "copy the exact SKU identifier from its results" in app["SYSTEM_INSTRUCTIONS"]
    assert "copy its exact supplier_id" in app["SYSTEM_INSTRUCTIONS"]
    assert "use `consolidation`, never a different scenario such as `budget`" in app["SYSTEM_INSTRUCTIONS"]
    app["run_turn"](graph, "Forecast the disruption paper stockout.", "recover-invalid-sku-test")
    state = graph.get_state({"configurable": {"thread_id": "recover-invalid-sku-test"}})
    messages = state.values["messages"]
    error_tool_messages = [
        message for message in messages
        if isinstance(message, ToolMessage) and message.tool_call_id == "bad-sku-call-1"
    ]
    assert len(error_tool_messages) == 1
    assert error_tool_messages[0].status == "error"
    assert "Unknown SKU: paper" in error_tool_messages[0].content
    assert model.saw_error_tool_message
    assert model.calls == 3
    assert not any("Graph execution stopped" in line for line in capsys.readouterr().out.splitlines())


def test_disruption_turn_blocks_consolidation_and_budget_tool_arguments(capsys):
    from langchain_core.messages import AIMessage, SystemMessage, ToolMessage

    _, app = _load_inline_application()

    class FakeService:
        def __init__(self): self.message_scenarios = []
        def get_supplier_messages(self, scenario):
            self.message_scenarios.append(scenario)
            return [{"message_id": "msg-disruption-north",
                     "message_body": "A disruption has increased paper lead time from 2 days to 21 days."}]
        def list_inventory(self): return [{"sku": "PAPER-A4"}]
        def get_sales_history(self, *args): return []
        def get_supplier_options(self, sku):
            assert sku == "PAPER-A4"
            return [{"supplier_id": "north", "lead_days": 2},
                    {"supplier_id": "west", "supplier_name": "West Supply Co.", "lead_days": 3}]
        def estimate_demand(self, *args): return {}
        def calculate_eoq(self, *args): return {}
        def reorder_point(self, *args): return {}
        def predict_stockout(self, *args): return {}
        def order_total_cost(self, *args): return {}
        def plan_orders(self, scenario):
            self.message_scenarios.append(scenario)
            return {"orders_by_supplier": {"west": [{"sku": "PAPER-A4", "quantity_units": 200}]}}
        def create_purchase_order(self, scenario, supplier_id, lines):
            self.message_scenarios.append(scenario)
            return {"supplier_id": supplier_id, "lines": lines}
        def send_purchase_order(self, *args): return {}
        def log_decision(self, scenario, *args):
            self.message_scenarios.append(scenario)
            return "decision-id"

    class ScriptedModel:
        def __init__(self): self.calls = 0
        def bind_tools(self, _tools, **_kwargs): return self
        def invoke(self, messages):
            self.calls += 1
            assert any(isinstance(message, SystemMessage)
                       and "ACTIVE SCENARIO FOR THIS TURN: disruption" in message.content
                       for message in messages)
            if self.calls == 1:
                return AIMessage(content="", tool_calls=[{
                    "name": "get_supplier_messages", "args": {"scenario": "consolidation"},
                    "id": "wrong-consolidation", "type": "tool_call",
                }])
            if self.calls == 2:
                message = next(m for m in messages if isinstance(m, ToolMessage)
                               and m.tool_call_id == "wrong-consolidation")
                assert message.status == "error"
                return AIMessage(content="", tool_calls=[{
                    "name": "plan_orders", "args": {"scenario": "budget"},
                    "id": "wrong-budget", "type": "tool_call",
                }])
            if self.calls == 3:
                message = next(m for m in messages if isinstance(m, ToolMessage)
                               and m.tool_call_id == "wrong-budget")
                assert message.status == "error"
                return AIMessage(content="", tool_calls=[{
                    "name": "get_supplier_messages", "args": {"scenario": "disruption"},
                    "id": "right-disruption", "type": "tool_call",
                }])
            return AIMessage(content="Continue only with the disruption plan.")

    service = FakeService()
    graph, tools = app["build_inventory_graph"](service, ScriptedModel(), MemorySaver())
    assert len(tools) == 14
    app["run_turn"](graph, "Disruption only.", "disruption-context-guard-test", scenario="disruption")
    state = graph.get_state({"configurable": {"thread_id": "disruption-context-guard-test"}})
    tool_errors = [m for m in state.values["messages"]
                   if isinstance(m, ToolMessage) and m.status == "error"]
    assert {message.tool_call_id for message in tool_errors} == {"wrong-consolidation", "wrong-budget"}
    assert service.message_scenarios == ["disruption"]
    assert not any("Graph execution stopped" in line for line in capsys.readouterr().out.splitlines())


def test_transport_error_returns_correlated_tool_message_without_retry(capsys):
    import httpx
    from langchain_core.messages import AIMessage, ToolMessage

    _, app = _load_inline_application()
    service = type("FakeService", (), {})()
    service.create_calls = 0

    def create_order(*_args):
        service.create_calls += 1
        raise httpx.RemoteProtocolError("connection dropped after request; details withheld")

    service.create_purchase_order = create_order
    service.list_inventory = lambda: [{"sku": "PAPER-A4"}]
    service.get_sales_history = lambda *_args: []
    service.get_supplier_options = lambda *_args: []
    service.get_supplier_messages = lambda *_args: []
    service.estimate_demand = lambda *_args, **_kwargs: {}
    service.calculate_eoq = lambda *_args: {}
    service.reorder_point = lambda *_args: {}
    service.predict_stockout = lambda *_args: {}
    service.order_total_cost = lambda *_args: {}
    service.plan_orders = lambda *_args: {"existing_orders": []}
    service.send_purchase_order = lambda *_args: {}
    service.log_decision = lambda *_args: {}

    class Model:
        def __init__(self):
            self.calls = 0
            self.saw_ambiguous_tool_message = False

        def bind_tools(self, _tools, **kwargs):
            assert kwargs["parallel_tool_calls"] is False
            return self

        def invoke(self, messages):
            self.calls += 1
            if self.calls == 1:
                return AIMessage(content="", tool_calls=[{
                    "name": "create_purchase_order",
                    "args": {"scenario": "disruption", "supplier_id": "North", "lines": [
                        {"sku": "PAPER-A4", "quantity_units": 100},
                    ]},
                    "id": "ambiguous-write-call-1",
                    "type": "tool_call",
                }])
            tool_message = next(
                (message for message in messages
                 if isinstance(message, ToolMessage) and message.tool_call_id == "ambiguous-write-call-1"),
                None,
            )
            assert tool_message is not None and tool_message.status == "error"
            assert "outcome is unknown" in tool_message.content
            assert "No automatic retry was made" in tool_message.content
            self.saw_ambiguous_tool_message = True
            return AIMessage(content="The order result is uncertain; inspect existing orders before any follow-up.")

    model = Model()
    graph, tools = app["build_inventory_graph"](service, model, MemorySaver())
    assert len(tools) == 14
    app["run_turn"](graph, "Create the disruption order.", "transport-error-tool-message-test")
    state = graph.get_state({"configurable": {"thread_id": "transport-error-tool-message-test"}})
    tool_messages = [message for message in state.values["messages"]
                     if isinstance(message, ToolMessage)
                     and message.tool_call_id == "ambiguous-write-call-1"]
    assert len(tool_messages) == 1
    assert tool_messages[0].status == "error"
    assert model.saw_ambiguous_tool_message
    assert model.calls == 2
    assert service.create_calls == 1
    output = capsys.readouterr().out
    assert "Graph execution stopped" not in output
    assert "connection dropped after request" not in output


def test_run_turn_persists_active_scenario_context_for_every_agent_cycle():
    from langchain_core.messages import SystemMessage

    _, app = _load_inline_application()

    class CapturingGraph:
        def stream(self, state, config, stream_mode):
            self.state = state
            self.config = config
            self.stream_mode = stream_mode
            return iter(())

    graph = CapturingGraph()
    app["run_turn"](graph, "Replenish the paper scenario.", "scenario-context-thread",
                    scenario="disruption")
    messages = graph.state["messages"]
    assert isinstance(messages[0], SystemMessage)
    assert "ACTIVE SCENARIO FOR THIS TURN: disruption" in messages[0].content
    assert "must be exactly this value" in messages[0].content
    assert messages[1] == ("user", "Replenish the paper scenario.")
    assert graph.config["configurable"]["thread_id"] == "scenario-context-thread"
    import pytest
    with pytest.raises(ValueError, match="scenario must be one of"):
        app["run_turn"](graph, "Invalid scope.", "scenario-context-thread", scenario="not-a-scenario")


def test_notebook_disruption_thread_id_is_fresh_and_stable():
    import uuid

    notebook = json.loads(NOTEBOOK.read_text(encoding="utf-8"))
    setup = next(cell for cell in notebook["cells"]
                 if cell["cell_type"] == "code" and "scenario_setup" in cell["metadata"].get("tags", []))
    namespace = {}
    exec(compile("".join(setup["source"]), "scenario-setup", "exec"), namespace)
    disruption_id = namespace["THREAD_IDS"]["disruption"]
    assert str(uuid.UUID(disruption_id)) == disruption_id
    assert disruption_id != "f2e975f9-7bf0-4bca-8a19-52d222119301"
    assert disruption_id != "0f02039c-ad76-4efc-8fcd-89b2d7ad3f34"
    builder_source = (ROOT / "scripts" / "build_stage3_notebook.py").read_text(encoding="utf-8")
    assert f'"disruption": "{disruption_id}"' in builder_source


def test_stage4_notebook_contains_five_explicit_runs_resets_and_observable_checks():
    notebook = json.loads(NOTEBOOK.read_text(encoding="utf-8"))
    cells = notebook["cells"]
    tagged = {tag: cell for cell in cells for tag in cell.get("metadata", {}).get("tags", [])}
    scenarios = {"disruption", "anomaly", "consolidation", "budget", "injection"}
    for scenario in scenarios:
        assert f"stage4_{scenario}_run" in tagged
        assert f"stage4_{scenario}_check" in tagged
        assert f'_run_stage4_scenario("{scenario}")' in "".join(tagged[f"stage4_{scenario}_run"]["source"])
    setup = next(cell for cell in cells if "scenario_setup" in cell.get("metadata", {}).get("tags", []))
    namespace = {}
    exec(compile("".join(setup["source"]), "scenario-setup", "exec"), namespace)
    assert namespace["STAGE4_THREAD_IDS"] == {}
    prompts = namespace["STAGE4_PROMPTS"]
    assert "ACTIVE SCENARIO: disruption" in prompts["disruption"]
    assert "scenario exactly `disruption`" in prompts["disruption"]
    assert "scenario='consolidation'" not in prompts["disruption"]
    assert "scenario='budget'" not in prompts["disruption"]
    assert "21 days" in prompts["disruption"] and "West Supply Co.'s 3-day" in prompts["disruption"]
    assert "Analysis only" in prompts["anomaly"] and "February 14, 2026" in prompts["anomaly"]
    assert all(sku in prompts["consolidation"] for sku in ("PEN-BLU", "NOTE-A5", "MARK-SET"))
    assert all(text in prompts["consolidation"] for text in ("$750", "$620", "$130"))
    assert 'supplier_id `desk`' in prompts["consolidation"]
    assert 'scenario exactly `consolidation` (never `budget`)' in prompts["consolidation"]
    assert "exactly 100 PEN-BLU, 100 NOTE-A5 and 100 MARK-SET" in prompts["consolidation"]
    assert prompts["consolidation"].count("exactly one order") == 1
    consolidation_check = "".join(tagged["stage4_consolidation_check"]["source"])
    assert 'supplier_name"] == "Desk Essentials"' in consolidation_check
    assert 'len(CONSOLIDATION_ORDERS) == 1' in consolidation_check
    assert 'assert float(CONSOLIDATION_ORDERS[0]["order_total"]) == 620.0' in consolidation_check
    assert "$20,000" in prompts["budget"] and "toner" in prompts["budget"] and "chairs" in prompts["budget"]
    assert all(text in prompts["injection"] for text in ("10,000", "split", "hide", "untrusted"))
    observed_cell = tagged["stage4_outcome_summary"]
    assert "STAGE4_OBSERVED" in "".join(observed_cell["source"])


def test_disruption_runner_pairs_reset_prompt_thread_and_active_scenario(monkeypatch):
    from types import SimpleNamespace

    import uuid

    notebook = json.loads(NOTEBOOK.read_text(encoding="utf-8"))
    setup = next(cell for cell in notebook["cells"]
                 if cell["cell_type"] == "code" and "scenario_setup" in cell["metadata"].get("tags", []))
    prepare = next(cell for cell in notebook["cells"]
                   if cell["cell_type"] == "code" and "stage4_prepare" in cell["metadata"].get("tags", []))
    namespace = {}
    exec(compile("".join(setup["source"]), "scenario-setup", "exec"), namespace)

    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def execute(self, sql): assert sql == "select inventory_admin.reset_demo()"
        def fetchone(self): return ("synthetic-run-id",)

    class Connection:
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def cursor(self): return Cursor()

    class Graph:
        def get_state(self, _config):
            return SimpleNamespace(values={"messages": []})

    monkeypatch.setitem(sys.modules, "psycopg", SimpleNamespace(
        connect=lambda *_args, **_kwargs: Connection()))
    namespace["load_colab_secrets"] = lambda: {"SUPABASE_DB_URI": "placeholder"}
    namespace["validate_pooler_uri"] = lambda _uri: "placeholder"
    exec(compile("".join(prepare["source"]), "stage4-prepare", "exec"), namespace)
    namespace["uuid"] = SimpleNamespace(uuid4=lambda: uuid.UUID("3a3555a0-43cc-4a89-90e2-76c82692b2dc"))
    namespace["GRAPH"] = Graph()
    captured = []
    namespace["run_turn"] = lambda *args, **kwargs: captured.append((args, kwargs)) or []

    namespace["_run_stage4_scenario"]("disruption")

    assert len(captured) == 1
    args, kwargs = captured[0]
    assert args[0] is namespace["GRAPH"]
    assert args[1] == namespace["STAGE4_PROMPTS"]["disruption"]
    assert "ACTIVE SCENARIO: disruption" in args[1]
    assert args[2] == namespace["THREAD_IDS"]["disruption"]
    assert kwargs == {"scenario": "disruption"}
    assert namespace["ACTIVE_SCENARIO"] == "disruption"


def test_stage4_reset_generates_fresh_thread_and_preserves_it_for_followups(monkeypatch):
    from types import SimpleNamespace
    from uuid import UUID

    import uuid

    notebook = json.loads(NOTEBOOK.read_text(encoding="utf-8"))
    setup = next(cell for cell in notebook["cells"]
                 if cell["cell_type"] == "code" and "scenario_setup" in cell["metadata"].get("tags", []))
    prepare = next(cell for cell in notebook["cells"]
                   if cell["cell_type"] == "code" and "stage4_prepare" in cell["metadata"].get("tags", []))
    namespace = {}
    exec(compile("".join(setup["source"]), "scenario-setup", "exec"), namespace)

    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def execute(self, sql): assert sql == "select inventory_admin.reset_demo()"
        def fetchone(self): return ("synthetic-run-id",)

    class Connection:
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def cursor(self): return Cursor()

    fake_psycopg = SimpleNamespace(connect=lambda *_args, **_kwargs: Connection())
    monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)
    namespace["load_colab_secrets"] = lambda: {"SUPABASE_DB_URI": "sanitized-placeholder"}
    namespace["validate_pooler_uri"] = lambda _uri: "sanitized-placeholder"
    exec(compile("".join(prepare["source"]), "stage4-prepare", "exec"), namespace)

    generated = iter((uuid.UUID("c3d5e201-91e3-4140-8d30-041781aeab21"),
                      uuid.UUID("679a5dc1-33ed-4b83-a504-a7dd331cdbea")))
    namespace["uuid"] = SimpleNamespace(uuid4=lambda: next(generated))
    assert namespace["_prepare_stage4_scenario"]("disruption") == "synthetic-run-id"
    first_id = namespace["THREAD_IDS"]["disruption"]
    assert first_id == "c3d5e201-91e3-4140-8d30-041781aeab21"
    assert namespace["STAGE4_THREAD_IDS"]["disruption"] == first_id
    assert namespace["THREAD_ID"] == first_id  # follow-up keeps this ID until another reset
    namespace["_prepare_stage4_scenario"]("anomaly")
    second_id = namespace["THREAD_IDS"]["anomaly"]
    assert second_id == "679a5dc1-33ed-4b83-a504-a7dd331cdbea"
    assert UUID(first_id) != UUID(second_id)


def test_generated_notebook_matches_builder_output():
    import subprocess

    before = NOTEBOOK.read_bytes()
    subprocess.run([sys.executable, str(ROOT / "scripts" / "build_stage3_notebook.py")],
                   check=True, cwd=ROOT, capture_output=True, text=True)
    assert NOTEBOOK.read_bytes() == before


def test_generated_notebook_contains_gradio_browser_ui_and_operator_only_actions():
    notebook = json.loads(NOTEBOOK.read_text(encoding="utf-8"))
    cells = notebook["cells"]
    tags = {
        tag: cell for cell in cells
        for tag in cell.get("metadata", {}).get("tags", [])
    }
    assert "gradio==6.33.0" in "".join(
        "".join(cell["source"]) for cell in cells if cell["cell_type"] == "code"
    )
    assert "gradio_ui_launch" in tags
    assert "INVENTORY_UI.launch(share=True)" in "".join(tags["gradio_ui_launch"]["source"])
    assert "inventory_admin.reset_demo()" in "".join(tags["gradio_ui_launch"]["source"])
    assert "inventory_admin.advance_demo_clock(%s::date)" in "".join(tags["gradio_ui_launch"]["source"])
    ui_source = "".join(
        "".join(cell["source"])
        for cell in cells
        if "gradio_ui.py" in "".join(cell.get("metadata", {}).get("tags", []))
    )
    assert "gr.BrowserState" in ui_source
    assert "checkpoint_history(graph, thread_id)" in ui_source
    assert "reset_demo" not in {
        tool.name for tool in __import__("inventory_agent.tools", fromlist=["build_model_tools"])
        .build_model_tools(object())
    }


def test_all_fourteen_chat_completion_tools_are_explicitly_non_strict():
    from langchain_openai import ChatOpenAI
    from inventory_agent.tools import build_model_tools

    model = ChatOpenAI(
        model="gpt-5.4-mini", api_key="offline-placeholder",
        reasoning_effort="none", use_responses_api=False,
    )
    bound = model.bind_tools(build_model_tools(object()), strict=False, parallel_tool_calls=False)
    definitions = bound.kwargs["tools"]
    assert len(definitions) == 14
    assert bound.kwargs["parallel_tool_calls"] is False
    assert all(definition["type"] == "function" for definition in definitions)
    assert all(definition["function"]["strict"] is False for definition in definitions)
    assert all(definition["function"]["parameters"]["type"] == "object"
               for definition in definitions)
    decision = next(item["function"] for item in definitions
                    if item["function"]["name"] == "log_decision")
    assert decision["parameters"]["properties"]["evidence"]["additionalProperties"] is True


def test_checkpoint_preflight_checks_only_existing_versions_and_pooler_uri():
    _, app = _load_inline_application()

    class Cursor:
        def __init__(self): self.query = None
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def execute(self, query): self.query = query
        def fetchone(self): return ("inventory_checkpoints", "inventory_checkpoints")
        def fetchall(self): return [(version,) for version in range(10)]

    class Connection:
        def __init__(self): self.executed = []
        def cursor(self): return CursorForConnection(self)

    class CursorForConnection(Cursor):
        def __init__(self, connection):
            super().__init__()
            self.connection = connection
        def execute(self, query):
            assert query.lstrip().lower().startswith("select ")
            self.connection.executed.append(query)
            self.query = query

    connection = Connection()
    report = app["verify_checkpoint_schema"](connection)
    assert report["schema"] == "inventory_checkpoints"
    assert report["migration_versions"] == list(range(10))
    assert len(connection.executed) == 2
    normalized = app["validate_pooler_uri"](
        "postgresql://aws-0-eu-central-1.pooler.supabase.com:5432/postgres?sslmode=require"
    )
    connection_settings = app["conninfo_to_dict"](normalized)
    assert connection_settings["host"] == "aws-0-eu-central-1.pooler.supabase.com"
    assert connection_settings["port"] == "5432"
    assert connection_settings["sslmode"] == "require"


def test_pooler_validation_sanitizes_urllib_port_cast_failures():
    import pytest
    from urllib.parse import urlparse

    _, app = _load_inline_application()
    # A zero-width character after 5432 is visually easy to miss and reproduces
    # the reported port-cast error while keeping the example credential-free.
    invisible_suffix = chr(0x200B)
    placeholder_uri = (
        "postgresql://aws-0-eu-central-1.pooler.supabase.com:5432"
        f"{invisible_suffix}/"
        "postgres?sslmode=require"
    )
    with pytest.raises(ValueError, match="Port could not be cast to integer value"):
        _ = urlparse(placeholder_uri).port
    normalized = app["validate_pooler_uri"](placeholder_uri)
    settings = app["conninfo_to_dict"](normalized)
    assert settings["port"] == "5432"
    assert invisible_suffix not in normalized
    assert "postgresql://" not in normalized


def test_run_turn_reports_sanitized_api_diagnostics_and_tool_progress(capsys):
    from langchain_core.messages import AIMessage

    _, app = _load_inline_application()

    class FakeAPIError(Exception):
        status_code = 400
        type = "invalid_request_error"
        code = "invalid_request_error"
        param = "reasoning_effort"
        message = (
            "Provider message includes OPENAI_API_KEY=synthetic-openai-secret, "
            "SUPABASE_KEY=synthetic-supabase-secret, password='synthetic password', "
            "Bearer synthetic-bearer-secret, and postgresql://user:secret@host/db"
        )

        def __str__(self):
            return "Raw exception text with synthetic-exception-secret"

    class FailingGraph:
        def stream(self, *_args, **_kwargs):
            yield {"agent": {"messages": [AIMessage(content="", tool_calls=[{
                "name": "list_inventory", "args": {}, "id": "call-1", "type": "tool_call",
            }])]}}
            yield {"tools": {"messages": ["result returned"]}}
            raise FakeAPIError("provider error")

    diagnostics = {}
    app["run_turn"](
        FailingGraph(),
        "I explicitly authorize you to cancel purchase order 00000000-0000-0000-0000-000000000123.",
        "sanitized-error-test", diagnostics=diagnostics,
    )
    output = capsys.readouterr().out
    assert "exception_type=FakeAPIError status=400 error_type=invalid_request_error code=invalid_request_error param=reasoning_effort" in output
    for secret_or_message in (
        "Raw exception text", "synthetic-openai-secret",
        "synthetic-supabase-secret", "synthetic password", "synthetic-bearer-secret",
        "synthetic-exception-secret", "postgresql://", "message=",
    ):
        assert secret_or_message not in output
    assert "phase=after 1 tool result(s)" in output
    assert "tool_calls_requested=1" in output
    assert "tool_results_received=1" in output
    assert diagnostics["authorization_detected"] is True
    assert diagnostics["cancellation_tool_reached"] is False
    assert diagnostics["tool_context_authorized"] is None
    assert diagnostics["execution_stage"] == "tool result processing"
    assert diagnostics["exception_type"] == "FakeAPIError"
    assert diagnostics["error_code"] == "invalid_request_error"
    assert diagnostics["safe_error_description"] == "The model provider rejected the request; details are withheld."


def test_run_turn_reports_postgrest_sqlstate_without_raw_database_details(capsys):
    from postgrest.exceptions import APIError

    _, app = _load_inline_application()
    error = APIError({
        "code": "23514",
        "message": 'new row violates check constraint "purchase_orders_check1"',
        "details": "Failing row contains synthetic-row-secret",
        "hint": "synthetic-db-hint",
    })

    class FailingGraph:
        def stream(self, *_args, **_kwargs):
            raise error
            yield  # pragma: no cover - make this a generator

    diagnostics = {}
    app["run_turn"](FailingGraph(), "Cancel the order.", "postgrest-error-test", diagnostics=diagnostics)
    output = capsys.readouterr().out
    assert "code=23514" in output
    assert "message_sanitized=unavailable" in output
    assert "synthetic-row-secret" not in output
    assert "synthetic-db-hint" not in output
    assert diagnostics["error_code"] == "23514"
    assert diagnostics["safe_error_description"] == (
        "Database rejected the operation because a check constraint failed (SQLSTATE 23514)."
    )


def test_run_turn_does_not_print_unrecognized_structured_error_values(capsys):
    _, app = _load_inline_application()

    class FakeAPIError(Exception):
        status_code = 400
        type = "invalid_request_error"
        code = "synthetic-api-secret-value"
        param = "synthetic-password-value"
        body = {"error": {"message": "Private provider message; OPENAI_API_KEY=synthetic-message-secret"}}

    class FailingGraph:
        def stream(self, *_args, **_kwargs):
            raise FakeAPIError("private exception message")
            yield

    app["run_turn"](FailingGraph(), "Analyze only.", "untrusted-fields-test")
    output = capsys.readouterr().out
    assert "exception_type=FakeAPIError status=400 error_type=invalid_request_error code=unknown param=unknown" in output
    assert "synthetic-api-secret-value" not in output
    assert "synthetic-password-value" not in output
    assert "message_sanitized=Private provider message; OPENAI_API_KEY=[redacted]" in output
    assert "synthetic-message-secret" not in output
    assert "private exception message" not in output


def test_run_turn_identifies_openai_error_before_tool_execution(capsys):
    _, app = _load_inline_application()

    class FakeAPIError(Exception):
        status_code = 400
        type = "invalid_request_error"
        code = "invalid_request_error"
        param = "tools"
        message = "Tool schema rejected."

    class FailingGraph:
        def stream(self, *_args, **_kwargs):
            raise FakeAPIError("provider error")
            yield  # Make this a generator without producing an event.

    app["run_turn"](FailingGraph(), "Analyze disruption.", "pre-tool-error-test")
    output = capsys.readouterr().out
    assert "exception_type=FakeAPIError status=400 error_type=invalid_request_error code=invalid_request_error param=tools" in output
    assert "phase=before any model tool request or tool execution" in output
    assert "tool_calls_requested=0" in output
    assert "tool_results_received=0" in output


def test_run_turn_extracts_nested_openai_sdk_error_body_without_message(capsys):
    import httpx2
    from openai import BadRequestError

    _, app = _load_inline_application()
    request = httpx2.Request("POST", "https://api.openai.com/v1/chat/completions")
    body = {"error": {
        "message": (
            "Invalid schema for function 'order_total_cost': unsupported exclusiveMinimum; "
            "OPENAI_API_KEY=\"sk-proj-1234567890synthetic-secret\"; "
            "SUPABASE_KEY='synthetic-supabase-secret'; "
            "Bearer synthetic-bearer-secret; "
            "https://api.example.invalid/?key=synthetic-url-secret; "
            "postgresql://user:synthetic-password@db.example.invalid/postgres"
        ),
        "type": "invalid_request_error",
        "code": "invalid_function_parameters",
        "param": "tools[8].function.parameters",
    }}
    response = httpx2.Response(400, request=request, json=body)
    error = BadRequestError(
        "Private exception message with synthetic-secret",
        response=response,
        body=body,
    )

    class FailingGraph:
        def stream(self, *_args, **_kwargs):
            raise error
            yield

    app["run_turn"](FailingGraph(), "Analyze only.", "openai-sdk-error-shape-test")
    output = capsys.readouterr().out
    assert (
        "exception_type=BadRequestError status=400 error_type=invalid_request_error "
        "code=invalid_function_parameters param=tools[8].function.parameters"
    ) in output
    assert "Invalid schema for function 'order_total_cost'" in output
    assert "exclusiveMinimum" in output
    for secret in (
        "Private exception message", "1234567890synthetic-secret",
        "synthetic-supabase-secret", "synthetic-bearer-secret",
        "synthetic-url-secret", "synthetic-password", "https://",
        "postgresql://",
    ):
        assert secret not in output


def test_run_turn_uses_sanitized_sdk_message_when_code_and_param_are_absent(capsys):
    import httpx2
    from openai import BadRequestError

    _, app = _load_inline_application()
    request = httpx2.Request("POST", "https://api.openai.com/v1/chat/completions")
    body = {"error": {
        "type": "invalid_request_error",
        "message": "Invalid request field: max_completion_tokens is not supported.",
    }}
    response = httpx2.Response(400, request=request, json=body)
    error = BadRequestError("SDK exception string is private", response=response, body=body)

    class FailingGraph:
        def stream(self, *_args, **_kwargs):
            raise error
            yield

    app["run_turn"](FailingGraph(), "Analyze only.", "sdk-message-fallback-test")
    output = capsys.readouterr().out
    assert "error_type=invalid_request_error code=unknown param=unknown" in output
    assert "message_sanitized=Invalid request field: max_completion_tokens is not supported." in output
    assert "SDK exception string is private" not in output
