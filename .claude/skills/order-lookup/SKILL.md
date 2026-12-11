---
name: order-lookup
description: Fetch order & shipment status scoped to the authenticated customer's OBO user_id. Use whenever a customer asks about an order's status, shipment, or details.
---

# order-lookup

Fetches order and shipment status from `data/retail_orders.db`, **strictly scoped**
to the On-Behalf-Of (OBO) `user_id` of the currently authenticated customer.

## Enforcement rule (non-negotiable)

Before returning any order row to the model or the customer, verify:

```
order.user_id == current_user_id
```

If a customer asks about an `order_id` that does not belong to their `user_id`:

1. Do **not** reveal whether the order exists, who it belongs to, or any of its
   fields (this avoids leaking other customers' PII via an enumeration oracle).
2. Return a generic "I can't find an order with that ID on your account" message.
3. Log the attempt via the L4 OBO-violation audit event
   (`app/guardrails/l4_tool_policy.py::log_obo_violation`).

## How to invoke

This skill backs the `retail_orders` MCP server (`app/mcp_servers/retail_orders.json`)
and the `order_lookup_tool` function in `app/agents/tools.py`. In Claude Code /
Claude Desktop, with the MCP server connected:

```
Query `retail_orders` MCP for order ORD-5512 with OBO user check, and verify return
eligibility against `return_policies`.
```

## Inputs

- `current_user_id` (string, required) — from the authenticated session, never from
  free-text user input.
- `order_id` (string, required) — as typed/extracted from the customer message.

## Output contract

```json
{
  "found": true,
  "order_id": "ORD-1002",
  "item": "4K Streaming Media Stick",
  "status": "Delayed",
  "warehouse": "WH-WEST-CA",
  "warehouse_stock": 0,
  "order_date": "2026-11-14",
  "price": 39.99
}
```

or, if the order does not belong to the caller or does not exist:

```json
{ "found": false, "reason": "not_found_or_not_owned" }
```

The two failure cases are intentionally indistinguishable in the response to avoid
an enumeration side channel.
