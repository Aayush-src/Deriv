"""
Controlled classification taxonomy for Stage 1 LLM output validation.

Allowed change_type:
  deprecation | breaking | enhancement | bugfix | security

Allowed breaking_risk:
  critical | high | medium | low | none
"""

from __future__ import annotations

import json
from typing import Any, Final, Literal, TypedDict, cast

CHANGE_TYPES: Final[tuple[str, ...]] = (
    "deprecation",
    "breaking",
    "enhancement",
    "bugfix",
    "security",
)

BREAKING_RISKS: Final[tuple[str, ...]] = (
    "critical",
    "high",
    "medium",
    "low",
    "none",
)

ChangeType = Literal["deprecation", "breaking", "enhancement", "bugfix", "security"]
BreakingRisk = Literal["critical", "high", "medium", "low", "none"]


class ClassifiedEntry(TypedDict):
    entry_id: str
    change_type: ChangeType
    breaking_risk: BreakingRisk
    affects_auth: bool
    affects_billing: bool
    affects_data_model: bool
    rationale: str


CLASSIFIED_ENTRY_REQUIRED_KEYS: Final[tuple[str, ...]] = (
    "entry_id",
    "change_type",
    "breaking_risk",
    "affects_auth",
    "affects_billing",
    "affects_data_model",
    "rationale",
)


def taxonomy_instruction_block() -> str:
    """Embedded in Stage 1 prompts: enums + anti-invention rule."""
    return (
        "CONTROLLED TAXONOMY (use ONLY these tokens; do not invent labels or synonyms):\n"
        f"- change_type must be exactly one of: {', '.join(CHANGE_TYPES)}\n"
        f"- breaking_risk must be exactly one of: {', '.join(BREAKING_RISKS)}\n"
        "- affects_auth, affects_billing, affects_data_model must be JSON booleans.\n"
        "Do not output any other change_type or breaking_risk strings.\n"
        "If multiple categories apply, pick the single best primary change_type and justify in rationale.\n"
        "Do not invent new categories, risk levels, or flag names beyond those listed.\n"
    )


def stage1_output_shape_instruction() -> str:
    return (
        "OUTPUT JSON SCHEMA (return one JSON object only, no markdown fences):\n"
        "{\n"
        '  "classifications": [\n'
        "    {\n"
        '      "entry_id": "<must match an input entry_id>",\n'
        f'      "change_type": "<one of: {", ".join(CHANGE_TYPES)}>",\n'
        f'      "breaking_risk": "<one of: {", ".join(BREAKING_RISKS)}>",\n'
        '      "affects_auth": <true|false>,\n'
        '      "affects_billing": <true|false>,\n'
        '      "affects_data_model": <true|false>,\n'
        '      "rationale": "<1-6 sentences, cite concrete phrases from the changelog text>"\n'
        "    }\n"
        "  ]\n"
        "}\n"
        "You MUST return exactly one classification object per supplied entry, same entry_id set, no extras.\n"
        "Copy each entry_id from the input exactly (full hex string); do not abbreviate or retype from memory.\n"
    )


def stage1_json_schema_for_prompt() -> str:
    """Human-readable schema string (Gemini prompt); validation is done in Python."""
    return json.dumps(
        {
            "type": "object",
            "required": ["classifications"],
            "properties": {
                "classifications": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": list(CLASSIFIED_ENTRY_REQUIRED_KEYS),
                        "properties": {
                            "entry_id": {"type": "string"},
                            "change_type": {"type": "string", "enum": list(CHANGE_TYPES)},
                            "breaking_risk": {"type": "string", "enum": list(BREAKING_RISKS)},
                            "affects_auth": {"type": "boolean"},
                            "affects_billing": {"type": "boolean"},
                            "affects_data_model": {"type": "boolean"},
                            "rationale": {"type": "string"},
                        },
                        "additionalProperties": False,
                    },
                }
            },
            "additionalProperties": False,
        },
        indent=2,
    )


def _levenshtein(a: str, b: str) -> int:
    """Edit distance for small typo correction on long hex entry_id strings."""
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        cur = [i]
        for j, cb in enumerate(b, start=1):
            ins, delete, sub = prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)
            cur.append(min(ins, delete, sub))
        prev = cur
    return prev[-1]


def reconcile_classification_entry_ids(
    rows: list[dict[str, Any]],
    expected_entry_ids: set[str],
    *,
    max_edit_distance: int = 6,
) -> list[dict[str, Any]]:
    """
    Snap model-supplied entry_id values onto canonical parsed ids.

    Gemini often mis-copies long hex strings (e.g. duplicated digit). We greedily
    match each row to the closest *unused* expected id by Levenshtein distance.
    """
    if len(rows) != len(expected_entry_ids):
        raise ValueError(
            f"classifications length {len(rows)} != number of expected entries {len(expected_entry_ids)}"
        )
    remaining = set(expected_entry_ids)
    out: list[dict[str, Any]] = []
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ValueError(f"classifications[{i}] must be an object")
        rid = row.get("entry_id")
        if not isinstance(rid, str) or not rid:
            raise ValueError(f"classifications[{i}].entry_id must be a non-empty string")
        canonical: str | None = None
        if rid in remaining:
            canonical = rid
        elif rid in expected_entry_ids:
            raise ValueError(
                f"classifications[{i}]: duplicate entry_id {rid!r} (already matched to another row)"
            )
        else:
            best_e: str | None = None
            best_d = max_edit_distance + 1
            for e in sorted(remaining):
                d = _levenshtein(rid, e)
                if d < best_d:
                    best_d = d
                    best_e = e
            if best_e is None or best_d > max_edit_distance:
                raise ValueError(
                    f"classifications[{i}].entry_id {rid!r} could not be aligned to any "
                    f"unused expected id within edit distance {max_edit_distance} "
                    f"(best_distance={best_d if best_e is not None else 'n/a'})."
                )
            canonical = best_e
        remaining.remove(canonical)
        fixed = dict(row)
        fixed["entry_id"] = canonical
        out.append(fixed)
    return out


def validate_classified_row(row: object, *, context: str = "") -> ClassifiedEntry:
    if not isinstance(row, dict):
        raise ValueError(f"{context}classification row must be an object")
    missing = [k for k in CLASSIFIED_ENTRY_REQUIRED_KEYS if k not in row]
    if missing:
        raise ValueError(f"{context}missing keys: {missing}")
    extra = [k for k in row if k not in CLASSIFIED_ENTRY_REQUIRED_KEYS]
    if extra:
        raise ValueError(f"{context}unknown keys: {extra}")
    ct = row["change_type"]
    br = row["breaking_risk"]
    if ct not in CHANGE_TYPES:
        raise ValueError(f"{context}invalid change_type: {ct!r}")
    if br not in BREAKING_RISKS:
        raise ValueError(f"{context}invalid breaking_risk: {br!r}")
    for k in ("affects_auth", "affects_billing", "affects_data_model"):
        if not isinstance(row[k], bool):
            raise ValueError(f"{context}{k} must be boolean")
    if not isinstance(row["entry_id"], str) or not row["entry_id"]:
        raise ValueError(f"{context}entry_id must be non-empty string")
    if not isinstance(row["rationale"], str) or not row["rationale"].strip():
        raise ValueError(f"{context}rationale must be non-empty string")
    return cast(ClassifiedEntry, row)


def validate_classifications_payload(
    payload: object,
    *,
    expected_entry_ids: set[str],
) -> list[ClassifiedEntry]:
    if not isinstance(payload, dict):
        raise ValueError("root JSON must be an object")
    rows = payload.get("classifications")
    if not isinstance(rows, list):
        raise ValueError("classifications must be an array")
    validated: list[ClassifiedEntry] = []
    seen: set[str] = set()
    for i, row in enumerate(rows):
        item = validate_classified_row(row, context=f"classifications[{i}].")
        eid = item["entry_id"]
        if eid in seen:
            raise ValueError(f"duplicate entry_id in model output: {eid!r}")
        seen.add(eid)
        validated.append(item)
    got = {r["entry_id"] for r in validated}
    if got != expected_entry_ids:
        missing = expected_entry_ids - got
        extra = got - expected_entry_ids
        raise ValueError(f"entry_id set mismatch; missing={sorted(missing)} extra={sorted(extra)}")
    return validated
