"""
app/agents/inventory_agent.py — InventoryAgent: checks warehouse stock & nearest
fulfillment center, per the spec's exact subagent definition ("Invoke InventoryAgent
to find alternative SKUs/warehouses when an item is out of stock").
"""
from __future__ import annotations

from app.agents.tools import inventory_substitute_tool


def resolve_inventory(order: dict) -> dict:
    """Given an order dict (from order_lookup_tool), checks if the ordered SKU is
    out of stock at the order's home warehouse and, if so, looks for a substitute
    warehouse with stock."""
    if order.get("warehouse_stock", 0) > 0:
        return {"substitution_needed": False}

    substitute = inventory_substitute_tool(
        sku=order.get("sku", ""), home_warehouse=order.get("warehouse", "")
    )

    return {"substitution_needed": True, **substitute}
