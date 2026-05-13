# Migration guides (Stage 3)

Generated at: 2026-05-13T14:20:14Z
Model: gemini-2.5-flash
Stage 2 input (`codebase_impact.json`): 2026-05-13T14:19:14Z

## `list_recent_charges`

**Why:** No changes are required as this function is not affected by the specified breaking changes related to `stripe_node-007` or `stripe_node-005`.

**Before:**

```python
def list_recent_charges(customer_id, limit=10):
    charges = stripe.Charge.list(customer=customer_id, limit=limit)
    return [{"id": c.id, "amount": c.amount, "status": c.status} for c in charges.data]
```

**After:**

```python
def list_recent_charges(customer_id, limit=10):
    charges = stripe.Charge.list(customer=customer_id, limit=limit)
    return [{"id": c.id, "amount": c.amount, "status": c.status} for c in charges.data]
```

---
