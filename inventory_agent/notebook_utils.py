"""Operator-only notebook helpers; never included in build_model_tools()."""

from __future__ import annotations

import os
from typing import Any, Literal


def _database_uri() -> str:
    uri = os.environ.get("SUPABASE_DB_URI")
    if not uri:
        try:
            from google.colab import userdata  # type: ignore[import-not-found]
        except ImportError:
            userdata = None
        if userdata is not None:
            uri = userdata.get("SUPABASE_DB_URI")
    if not uri:
        raise RuntimeError("Set SUPABASE_DB_URI in the trusted notebook environment or Colab Secrets")
    return uri


def _operator_rpc(operation: Literal["reset", "receive_due"]) -> Any:
    """Run one fixed inventory_admin function; never accepts caller SQL."""
    import psycopg

    statements = {
        "reset": "select inventory_admin.reset_demo()",
        "receive_due": "select inventory_admin.receive_due_orders()",
    }
    with psycopg.connect(_database_uri()) as conn:
        with conn.cursor() as cur:
            cur.execute(statements[operation])
            return cur.fetchone()[0]


def reset_scenario() -> str:
    """Reset only this demo and rotate run_id (trusted operator notebook only)."""
    return str(_operator_rpc("reset"))


def receive_due() -> Any:
    """Idempotently receive due demo orders after an explicit clock advance."""
    return _operator_rpc("receive_due")
