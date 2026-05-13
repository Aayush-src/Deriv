# Developer impact report

_Generated: `2026-05-13T14:31:17Z` (assembled from on-disk artifacts by `impact_report.py`)_

## Executive Summary

| Metric | Value |
| --- | ---: |
| Total changelog entries in `parsed_changelogs/` (persisted **after** the 90-day filter at parse time) | **26** |
| Entries classified in Stage 1 (`classified_changes.json`) | **26** |
| Classifications flagged **breaking** or **high/critical** risk | **6** |
| Functions marked **affected** in Stage 2 (`codebase_impact.json`) | **1** |

Notes:

- **Ingestion vs filter:** Parsed JSON only contains rows kept after the 90-day cutoff; older changelog rows are discarded before Stage 1 in this pipeline, so the first row in the table above is both "retained" and "recent" relative to that filter.

## Breaking Changes by Source

### `openai_python`

| entry_id | change_type | breaking_risk | Rationale (excerpt) |
| --- | --- | --- | --- |
| openai_python-003 | breaking | high | The entry includes "remove legacy python cli" and "rename legacy python cli entrypoint" under "Chores," which constit... |
| openai_python-008 | breaking | high | This entry includes a "Bug Fix" that "make type required in ResponseInputMessageItem," which is a breaking change for... |
| openai_python-012 | breaking | high | This entry states "The GA ComputerTool now uses the CompuerTool class. The 'computer_use_preview' tool is moved to Co... |
| openai_python-013 | breaking | high | This entry explicitly states "remove prompt_cache_key param from responses, phase field from message types" under "Fe... |

### `stripe_node`

| entry_id | change_type | breaking_risk | Rationale (excerpt) |
| --- | --- | --- | --- |
| stripe_node-005 | breaking | critical | This is a major version release explicitly stating "The breaking changes in this release are prefixed with ⚠️ below" ... |
| stripe_node-007 | breaking | critical | This is a major version release explicitly stating "contains breaking changes (prefixed with ⚠️ below)" and providing... |

## Codebase Impact

- **Scope:** `stripe`  
- **Generated:** `2026-05-13T14:19:14Z`  
- **Model:** `gemini-2.5-flash`

- **High-risk Stripe entry ids (Stage 2 input):** stripe_node-005, stripe_node-007


| function | affected | related_entry_ids | Summary |
| --- | --- | --- | --- |
| create_payment_intent | False |  | The function uses `stripe.PaymentIntent.create` with integer `amount` (in cents), which is not a `decimal_string` field affected by `stripe_node-007`. The in... |
| list_recent_charges | True |  | The function uses `stripe.Charge.list` and accesses `id`, `amount`, `status`. `Charge.amount` is an integer (in cents), not a `decimal_string` field affected... |
| create_customer | False |  | The function uses `stripe.Customer.create` with `email`, `name`, and `metadata`. None of these parameters or the basic Customer object structure are affected... |

## Migration Guides

- **Validation:** 1/1 migration block(s) marked `ready_to_apply` in `migration_validation.json`.

```markdown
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

_(truncated; see `migration_guides.md` for full content.)_
```

## Unaffected Sources

- **Stage 2 scope:** This run’s codebase impact analysis is **Stripe-only** (`codebase_impact.json` scope). Other configured changelog sources are not evaluated against `codebase_snippet.py` in Stage 2.

- **`openai_python`** (OpenAI Python SDK): 17 parsed entr(y/ies) in the 90-day window; no Stripe Stage 2 function-level impact (by design).

- **`twilio`** (Twilio Changelog): 0 parsed entr(y/ies) in the 90-day window; no Stripe Stage 2 function-level impact (by design).


**Functions analyzed but not marked affected:** `create_payment_intent`, `create_customer`

## Security Alerts, if any

_No `change_type: security` entries in `classified_changes.json` for this run._

## Version Pinning Recommendation, if attempted

_`version_pinning.md` was not produced for this run (optional / not attempted)._
