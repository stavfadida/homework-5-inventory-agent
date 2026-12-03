"""Gradio browser UI for the existing persistent inventory-agent runtime."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any, Callable

from .service import SCENARIOS, _as_rows
from .stage3 import run_turn, turn_config


def new_thread_id() -> str:
    """Return a fresh identifier for one scenario conversation."""
    return str(uuid.uuid4())


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(part.get("text", "")) for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return ""


def checkpoint_history(graph: Any, thread_id: str) -> list[dict[str, str]]:
    """Restore user/assistant chat messages from the existing graph checkpointer."""
    snapshot = graph.get_state(turn_config(thread_id))
    messages = snapshot.values.get("messages", []) if snapshot and snapshot.values else []
    history: list[dict[str, str]] = []
    for message in messages:
        role = getattr(message, "type", None)
        if role == "human":
            role = "user"
        elif role == "ai":
            if getattr(message, "tool_calls", None):
                continue
            role = "assistant"
        else:
            continue
        text = _message_text(getattr(message, "content", ""))
        if text:
            history.append({"role": role, "content": text})
    return history


def dashboard_snapshot(service: Any, scenario: str) -> tuple[str, str, list[dict[str, Any]]]:
    """Read current demo date, remaining shared budget, and this scenario's orders."""
    if scenario not in SCENARIOS:
        raise ValueError("Choose one of the existing scenarios.")
    state = service._get_state()
    remaining = Decimal(str(state["shared_budget"])) - Decimal(str(state.get("budget_reserved", 0)))
    budget = f'{state.get("currency", "USD")} {remaining:,.2f}'
    orders = _as_rows(service._rpc("read_purchase_orders", {"p_scenario": scenario}))
    return str(state["simulated_date"]), budget, orders


def _session_for_run(session: Any, run_id: str, scenario: str) -> tuple[dict[str, Any], str]:
    """Keep browser thread IDs only while they belong to the current demo run."""
    data = dict(session) if isinstance(session, dict) else {}
    threads = data.get("threads") if isinstance(data.get("threads"), dict) else {}
    if str(data.get("run_id", "")) != str(run_id):
        threads = {}
    else:
        threads = dict(threads)
    thread_id = threads.get(scenario)
    if not isinstance(thread_id, str) or not thread_id.strip():
        thread_id = new_thread_id()
        threads[scenario] = thread_id
    data.update({"run_id": str(run_id), "scenario": scenario, "threads": threads})
    return data, thread_id


def build_gradio_ui(
    runtime: dict[str, Any],
    *,
    reset_demo: Callable[[str], Any],
    advance_clock: Callable[[str], Any],
) -> Any:
    """Build a Gradio app around the already-created graph/service/checkpointer.

    ``reset_demo`` and ``advance_clock`` are operator callbacks wired to the
    existing notebook-only admin functions. They are never model tools.
    """
    import gradio as gr

    graph = runtime["graph"]
    service = runtime["service"]
    scenario_choices = sorted(SCENARIOS)
    default_scenario = "disruption"

    def snapshot(scenario: str) -> tuple[str, str, list[dict[str, Any]]]:
        return dashboard_snapshot(service, scenario)

    def restore_session(saved: Any, scenario: str | None = None) -> tuple[Any, ...]:
        saved_scenario = saved.get("scenario") if isinstance(saved, dict) else None
        selected = scenario if scenario in SCENARIOS else (
            saved_scenario if saved_scenario in SCENARIOS else default_scenario
        )
        current = service._get_state()
        session, thread_id = _session_for_run(saved, str(current["run_id"]), selected)
        today, budget, orders = snapshot(selected)
        history = checkpoint_history(graph, thread_id)
        return session, selected, history, today, budget, orders, f"Thread ID: {thread_id}"

    def change_scenario(scenario: str, saved: Any) -> tuple[Any, ...]:
        session, _selected, history, today, budget, orders, thread_label = restore_session(saved, scenario)
        return session, history, today, budget, orders, thread_label

    def submit_message(message: str, selected: str, saved: Any) -> tuple[Any, ...]:
        text = (message or "").strip()
        if not text:
            session, _, history, today, budget, orders, thread_label = restore_session(saved, selected)
            return history, "", session, today, budget, orders, thread_label
        current = service._get_state()
        session, thread_id = _session_for_run(saved, str(current["run_id"]), selected)
        run_turn(graph, text, thread_id, scenario=selected)
        history = checkpoint_history(graph, thread_id)
        last_user = max((i for i, item in enumerate(history) if item["role"] == "user"), default=-1)
        if not any(item["role"] == "assistant" for item in history[last_user + 1:]):
            history.append({
                "role": "assistant",
                "content": "The agent turn ended without a response. Check the sanitized diagnostic in the notebook output.",
            })
        today, budget, orders = snapshot(selected)
        return history, "", session, today, budget, orders, f"Thread ID: {thread_id}"

    def reset_selected(scenario: str, saved: Any) -> tuple[Any, ...]:
        try:
            reset_demo(scenario)
            current = service._get_state()
            session, thread_id = _session_for_run({}, str(current["run_id"]), scenario)
            today, budget, orders = snapshot(scenario)
        except Exception:
            raise gr.Error("The demo reset failed. Check the notebook output for details.") from None
        return session, [], today, budget, orders, f"Thread ID: {thread_id}"

    def advance_selected(new_date: str, scenario: str, saved: Any) -> tuple[Any, ...]:
        try:
            current = service._get_state()
            session, thread_id = _session_for_run(saved, str(current["run_id"]), scenario)
            advance_clock(new_date)
            today, budget, orders = snapshot(scenario)
            history = checkpoint_history(graph, thread_id)
        except Exception:
            raise gr.Error("Clock advancement failed. Check the notebook output for details.") from None
        return session, history, today, budget, orders, f"Thread ID: {thread_id}"

    with gr.Blocks(title="Inventory Agent") as demo:
        gr.Markdown("# Inventory Agent\nChat with the existing agent and manage the current simulation.")
        browser_session = gr.BrowserState({"run_id": "", "scenario": default_scenario, "threads": {}})
        scenario = gr.Dropdown(
            choices=scenario_choices, value=default_scenario, label="Scenario", interactive=True,
        )
        chatbot = gr.Chatbot(label="Conversation", type="messages", height=420)
        message = gr.Textbox(label="Message", placeholder="Enter a message for the inventory agent", lines=2)
        send = gr.Button("Send", variant="primary")
        thread_label = gr.Markdown()
        gr.Markdown("## Simulation status")
        simulated_date = gr.Textbox(label="Simulated date", interactive=False)
        remaining_budget = gr.Textbox(label="Remaining budget", interactive=False)
        orders = gr.JSON(label="Orders in the current run and scenario")
        gr.Markdown("Reset uses the existing shared demo reset, which restores the common run data for all scenarios.")
        reset = gr.Button("Reset selected scenario", variant="stop")
        new_date = gr.Textbox(label="Advance simulated clock to (YYYY-MM-DD)")
        advance = gr.Button("Advance clock")

        demo.load(
            restore_session,
            inputs=[browser_session],
            outputs=[browser_session, scenario, chatbot, simulated_date, remaining_budget, orders, thread_label],
        )
        scenario.change(
            change_scenario,
            inputs=[scenario, browser_session],
            outputs=[browser_session, chatbot, simulated_date, remaining_budget, orders, thread_label],
        )
        send.click(
            submit_message,
            inputs=[message, scenario, browser_session],
            outputs=[chatbot, message, browser_session, simulated_date, remaining_budget, orders, thread_label],
        )
        message.submit(
            submit_message,
            inputs=[message, scenario, browser_session],
            outputs=[chatbot, message, browser_session, simulated_date, remaining_budget, orders, thread_label],
        )
        reset.click(
            reset_selected,
            inputs=[scenario, browser_session],
            outputs=[browser_session, chatbot, simulated_date, remaining_budget, orders, thread_label],
        )
        advance.click(
            advance_selected,
            inputs=[new_date, scenario, browser_session],
            outputs=[browser_session, chatbot, simulated_date, remaining_budget, orders, thread_label],
        )
    return demo
