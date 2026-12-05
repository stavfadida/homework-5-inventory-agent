from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor
from types import ModuleType, SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import MemorySaver

from inventory_agent import gradio_ui
from inventory_agent.stage3 import build_inventory_graph, turn_config


class Message:
    def __init__(self, kind, content, tool_calls=None):
        self.type = kind
        self.content = content
        self.tool_calls = tool_calls or []


class FakeGraph:
    def __init__(self):
        self.messages = []
        self.configs = []

    def get_state(self, config):
        self.configs.append(config)
        return SimpleNamespace(values={"messages": list(self.messages)})


class FakeService:
    def __init__(self):
        self.state = {
            "run_id": "run-1", "simulated_date": "2026-03-01", "currency": "USD",
            "shared_budget": "20000.00", "budget_reserved": "125.50",
        }
        self.orders = [{"order_id": "order-1", "status": "draft"}]

    def _get_state(self):
        return dict(self.state)

    def _rpc(self, name, params):
        assert name == "read_purchase_orders"
        assert params == {"p_scenario": "disruption"}
        return list(self.orders)


class FakeComponent:
    def __init__(self, demo, label=None, **kwargs):
        self.label = label
        self.kwargs = kwargs
        self.events = {}
        demo.components.append(self)

    def click(self, fn, inputs=None, outputs=None):
        self.events["click"] = fn

    def submit(self, fn, inputs=None, outputs=None):
        self.events["submit"] = fn

    def change(self, fn, inputs=None, outputs=None):
        self.events["change"] = fn


class FakeBlocks:
    def __init__(self, fake_gradio, **kwargs):
        self.fake_gradio = fake_gradio
        self.components = []
        self.load_event = None

    def __enter__(self):
        self.fake_gradio.current = self
        return self

    def __exit__(self, *_args):
        return False

    def load(self, fn, inputs=None, outputs=None):
        self.load_event = fn


class FakeGradio(ModuleType):
    def __init__(self):
        super().__init__("gradio")
        self.current = None
        self.Blocks = lambda **kwargs: FakeBlocks(self, **kwargs)
        self.Error = RuntimeError
        for name in ("Markdown", "Dropdown", "Chatbot", "Textbox", "Button", "JSON", "BrowserState"):
            if name == "BrowserState":
                setattr(self, name, lambda value=None, **kwargs: FakeComponent(
                    self.current, label=None, value=value, **kwargs
                ))
            else:
                setattr(self, name, self._component)

    def _component(self, *args, **kwargs):
        label = kwargs.pop("label", args[0] if args else None)
        return FakeComponent(self.current, label=label, **kwargs)


def test_turn_config_is_the_persistent_thread_config_used_by_run_turn():
    assert turn_config("thread-1") == {
        "configurable": {"thread_id": "thread-1"}, "recursion_limit": 30,
    }
    with pytest.raises(ValueError, match="explicit unique thread_id"):
        turn_config(" ")


def test_checkpoint_history_restores_only_user_and_final_assistant_messages():
    graph = FakeGraph()
    graph.messages = [
        Message("system", "scenario context"),
        Message("human", "Check stock."),
        Message("ai", "", tool_calls=[{"name": "list_inventory"}]),
        Message("tool", "inventory result"),
        Message("ai", [{"type": "text", "text": "Stock is available."}]),
    ]

    assert gradio_ui.checkpoint_history(graph, "thread-1") == [
        {"role": "user", "content": "Check stock."},
        {"role": "assistant", "content": "Stock is available."},
    ]
    assert graph.configs == [turn_config("thread-1")]


def test_dashboard_reads_current_run_and_remaining_shared_budget():
    service = FakeService()

    today, budget, orders = gradio_ui.dashboard_snapshot(service, "disruption")

    assert today == "2026-03-01"
    assert budget == "USD 19,874.50"
    assert orders == service.orders


def test_browser_session_keeps_scenario_threads_and_discards_them_after_demo_reset():
    first, disruption_id = gradio_ui._session_for_run({}, "run-1", "disruption")
    same_run, same_id = gradio_ui._session_for_run(first, "run-1", "disruption")
    other_scenario, other_id = gradio_ui._session_for_run(same_run, "run-1", "budget")
    reset_run, reset_id = gradio_ui._session_for_run(other_scenario, "run-2", "disruption")

    assert same_id == disruption_id
    assert other_id != disruption_id
    assert reset_id not in {disruption_id, other_id}
    assert reset_run["threads"] == {"disruption": reset_id}


def test_gradio_callbacks_use_existing_graph_and_operator_only_controls(monkeypatch):
    fake_gradio = FakeGradio()
    monkeypatch.setitem(sys.modules, "gradio", fake_gradio)
    graph = FakeGraph()
    service = FakeService()
    runtime = {"graph": graph, "service": service}
    calls = []

    def fake_run_turn(existing_graph, prompt, thread_id, *, scenario, diagnostics=None):
        assert existing_graph is graph
        calls.append((prompt, thread_id, scenario))
        graph.messages.extend([Message("human", prompt), Message("ai", "Agent reply.")])
        return [{"agent": {"messages": [graph.messages[-1]]}}]

    monkeypatch.setattr(gradio_ui, "run_turn", fake_run_turn)

    def reset_demo(selected):
        calls.append(("reset", selected))
        service.state.update(run_id="run-2", simulated_date="2026-03-01", budget_reserved="0")
        service.orders = []

    def advance_clock(new_date):
        calls.append(("advance", new_date))
        service.state["simulated_date"] = new_date

    demo = gradio_ui.build_gradio_ui(runtime, reset_demo=reset_demo, advance_clock=advance_clock)
    session, selected, history, today, budget, orders, _label = demo.load_event(
        {"run_id": "", "scenario": "disruption", "threads": {}}
    )
    assert selected == "disruption"
    assert history == []
    assert today == "2026-03-01"
    assert budget == "USD 19,874.50"
    assert orders == service.orders

    components = {component.label: component for component in demo.components if component.label}
    chat_history, cleared_message, session, today, budget, orders, _label, _diagnostics = components["Send"].events[
        "click"
    ]("Check the paper stock.", "disruption", session)
    assert calls[0][0] == "Check the paper stock."
    assert calls[0][2] == "disruption"
    assert graph.configs[-1]["configurable"]["thread_id"] == calls[0][1]
    assert chat_history[-1] == {"role": "assistant", "content": "Agent reply."}
    assert cleared_message == ""

    restored_session, restored_scenario, restored_history, *_ = demo.load_event(session)
    assert restored_scenario == "disruption"
    assert restored_session["threads"]["disruption"] == calls[0][1]
    assert restored_history == chat_history

    session, cleared_history, today, budget, orders, _label = components[
        "Reset selected scenario"
    ].events["click"]("disruption", restored_session)
    assert calls[-1] == ("reset", "disruption")
    assert cleared_history == []
    assert today == "2026-03-01"
    assert budget == "USD 20,000.00"
    assert orders == []
    assert session["run_id"] == "run-2"
    assert session["threads"]["disruption"] != calls[0][1]

    session, _history, today, budget, orders, _label = components["Advance clock"].events["click"](
        "2026-03-04", "disruption", session
    )
    assert calls[-1] == ("advance", "2026-03-04")
    assert today == "2026-03-04"
    assert budget == "USD 20,000.00"
    assert orders == []


def test_failed_agent_turn_keeps_prompt_visible_and_send_can_continue(monkeypatch, capsys):
    fake_gradio = FakeGradio()
    monkeypatch.setitem(sys.modules, "gradio", fake_gradio)
    graph = FakeGraph()
    service = FakeService()
    calls = []

    def flaky_run_turn(existing_graph, prompt, thread_id, *, scenario, diagnostics=None):
        assert existing_graph is graph
        calls.append((prompt, thread_id, scenario))
        if len(calls) == 1:
            # run_turn reports graph failures to notebook output and returns partial updates.
            print("[run error] sanitized diagnostic")
            diagnostics.update({
                "execution_stage": "model invocation",
                "exception_type": "RuntimeError",
                "safe_error_description": "Runtime failure; details withheld.",
            })
            return []
        graph.messages.extend([Message("human", prompt), Message("ai", "Agent reply.")])
        return [{"agent": {"messages": [graph.messages[-1]]}}]

    monkeypatch.setattr(gradio_ui, "run_turn", flaky_run_turn)
    demo = gradio_ui.build_gradio_ui(
        {"graph": graph, "service": service},
        reset_demo=lambda _scenario: None,
        advance_clock=lambda _date: None,
    )
    session, *_ = demo.load_event({"run_id": "", "scenario": "disruption", "threads": {}})
    send = next(c for c in demo.components if c.label == "Send").events["click"]

    failed_history, cleared, session, *_ = send("Check the delay.", "disruption", session)
    assert failed_history[-2:] == [
        {"role": "user", "content": "Check the delay."},
        {"role": "assistant", "content": gradio_ui._TURN_FAILURE_NOTICE},
    ]
    assert cleared == ""

    normal_history, cleared, session, *_ = send("Check the stock.", "disruption", session)
    assert normal_history[-2:] == [
        {"role": "user", "content": "Check the stock."},
        {"role": "assistant", "content": "Agent reply."},
    ]
    assert cleared == ""

    cancellation = "Please cancel the matching sent order using the validated delay message."
    cancellation_history, _cleared, _session, *_ = send(cancellation, "disruption", session)
    assert calls[-1] == (cancellation, calls[0][1], "disruption")
    assert cancellation_history[-2] == {"role": "user", "content": cancellation}
    assert "sanitized diagnostic" in capsys.readouterr().out


def test_exact_live_cancellation_authorization_reaches_tool_through_gradio(monkeypatch, capsys):
    exact_prompt = (
        "I explicitly authorize you to cancel purchase order "
        "b1ac55e5-fb86-4bf2-a17f-8721cbfe9b90. The matching validated supplier "
        "delay message is msg-random-20260313-931286b2. Please use the "
        "cancel_purchase_order tool to cancel this exact order."
    )
    order_id = "b1ac55e5-fb86-4bf2-a17f-8721cbfe9b90"
    message_id = "msg-random-20260313-931286b2"

    class CancellationService:
        def __init__(self):
            self.authorization = []

        def _get_state(self):
            return {"run_id": "run-1", "simulated_date": "2026-03-13",
                    "currency": "USD", "shared_budget": "20000", "budget_reserved": "0"}

        def _rpc(self, name, params):
            assert name == "read_purchase_orders"
            assert params == {"p_scenario": "disruption"}
            return []

        def cancel_purchase_order(
            self, requested_order_id, *, user_authorized=False, scenario=None,
            message_id=None,
        ):
            self.authorization.append((
                requested_order_id, user_authorized, scenario, message_id,
            ))
            return {"order_id": requested_order_id, "status": "cancelled"}

    class ExactPromptModel:
        def __init__(self):
            self.calls = 0
            self.seen_user_prompt = None

        def bind_tools(self, _tools, **_kwargs):
            return self

        def invoke(self, messages):
            self.calls += 1
            if self.calls == 1:
                user = next(message for message in messages if isinstance(message, HumanMessage))
                self.seen_user_prompt = user.content
                return AIMessage(content="", tool_calls=[{
                    "name": "cancel_purchase_order",
                    "args": {"order_id": order_id, "scenario": "disruption",
                             "message_id": message_id},
                    "id": "exact-live-cancel", "type": "tool_call",
                }])
            return AIMessage(content="Cancellation request was authorized and processed.")

    fake_gradio = FakeGradio()
    monkeypatch.setitem(sys.modules, "gradio", fake_gradio)
    service = CancellationService()
    model = ExactPromptModel()
    graph, _tools = build_inventory_graph(service, model, MemorySaver())
    demo = gradio_ui.build_gradio_ui(
        {"graph": graph, "service": service},
        reset_demo=lambda _scenario: None,
        advance_clock=lambda _date: None,
    )
    session, *_ = demo.load_event({"run_id": "", "scenario": "disruption", "threads": {}})
    send = next(component for component in demo.components if component.label == "Send")

    # Gradio runs synchronous callbacks in a worker thread; LangGraph then
    # dispatches graph nodes/tools through its own executor boundary.
    with ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(
            send.events["click"], exact_prompt, "disruption", session,
        ).result()
    history, _cleared, _session, *_rest, diagnostics = result

    assert model.seen_user_prompt == exact_prompt
    assert service.authorization == [(order_id, True, "disruption", message_id)]
    assert diagnostics["authorization_detected"] is True
    assert diagnostics["cancellation_tool_reached"] is True
    assert diagnostics["tool_context_authorized"] is True
    assert diagnostics["execution_stage"] == "turn completed"
    diagnostic = capsys.readouterr().out
    assert "[cancel auth diagnostic] run_turn_detected=true" in diagnostic
    assert "[cancel auth diagnostic] tool_context_authorized=true" in diagnostic
    assert history[-2] == {"role": "user", "content": exact_prompt}
    assert history[-1] == {
        "role": "assistant", "content": "Cancellation request was authorized and processed."
    }


def test_gradio_turn_exception_is_shown_without_raw_error_or_secret(monkeypatch, capsys):
    fake_gradio = FakeGradio()
    monkeypatch.setitem(sys.modules, "gradio", fake_gradio)
    graph = FakeGraph()
    service = FakeService()

    def failing_run_turn(_graph, _prompt, _thread_id, *, scenario, diagnostics=None):
        assert scenario == "disruption"
        raise RuntimeError("OPENAI_API_KEY=synthetic-secret postgresql://user:password@host/db")

    monkeypatch.setattr(gradio_ui, "run_turn", failing_run_turn)
    demo = gradio_ui.build_gradio_ui(
        {"graph": graph, "service": service},
        reset_demo=lambda _scenario: None,
        advance_clock=lambda _date: None,
    )
    session, *_ = demo.load_event({"run_id": "", "scenario": "disruption", "threads": {}})
    send = next(c for c in demo.components if c.label == "Send").events["click"]

    history, cleared, _session, today, budget, orders, thread_label, diagnostics = send(
        "Read the current paper status.", "disruption", session
    )

    assert history[-2:] == [
        {"role": "user", "content": "Read the current paper status."},
        {"role": "assistant", "content": gradio_ui._TURN_FAILURE_NOTICE},
    ]
    assert cleared == ""
    assert today == "2026-03-01"
    assert budget == "USD 19,874.50"
    assert orders == service.orders
    assert thread_label.startswith("Thread ID:")
    assert diagnostics == {
        "authorization_detected": None,
        "cancellation_tool_reached": False,
        "tool_context_authorized": None,
        "execution_stage": "Gradio callback or run_turn setup",
        "exception_type": "RuntimeError",
        "error_code": None,
        "safe_error_description": "An unexpected error occurred; details are withheld.",
    }
    output = capsys.readouterr().out
    assert "phase=agent turn exception_type=RuntimeError" in output
    for secret in ("synthetic-secret", "postgresql://", "password@host", "OPENAI_API_KEY="):
        assert secret not in output


def test_gradio_633_builds_the_ui_with_real_components():
    gradio = pytest.importorskip("gradio")
    from importlib.metadata import version

    assert version("gradio") == "6.33.0"
    demo = gradio_ui.build_gradio_ui(
        {"graph": object(), "service": object()},
        reset_demo=lambda _scenario: None,
        advance_clock=lambda _date: None,
    )

    assert isinstance(demo, gradio.Blocks)
    assert demo.title == "Inventory Agent"
    components = demo.get_config_file()["components"]
    component_types = {component["type"] for component in components}
    assert {"browserstate", "chatbot", "dropdown", "textbox", "button", "json"} <= component_types


def test_postgrest_tool_error_exposes_only_safe_sqlstate_diagnostic():
    from postgrest.exceptions import APIError

    from inventory_agent.tools import _record_tool_failure, cancellation_context

    diagnostics = {
        "authorization_detected": True,
        "cancellation_tool_reached": True,
        "tool_context_authorized": True,
    }
    error = APIError({
        "code": "23514",
        "message": 'new row violates check constraint "purchase_orders_check1"',
        "details": "Failing row contains synthetic-order-secret",
        "hint": "synthetic-private-hint",
    })
    with cancellation_context(True, diagnostics):
        _record_tool_failure(error)

    assert diagnostics["execution_stage"] == "tool execution"
    assert diagnostics["exception_type"] == "APIError"
    assert diagnostics["error_code"] == "23514"
    assert diagnostics["safe_error_description"] == (
        "Database check constraint rejected the operation (SQLSTATE 23514)."
    )
    assert "synthetic-order-secret" not in str(diagnostics)
    assert "synthetic-private-hint" not in str(diagnostics)
