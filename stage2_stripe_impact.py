"""
Stage 2 (Stripe only): codebase impact analysis via one Gemini call.

Reads high-risk Stripe classifications from classified_changes.json,
enriches with parsed changelog bodies when available, includes codebase_snippet.py,
and writes codebase_impact.json with per-function impact rows.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from stage1_classify import (
    _append_jsonl,
    _gemini_generate_json,
    _load_env_file,
    _sha256_text,
    _utc_now_iso,
)

STRIPE_SOURCE_ID = "stripe_node"
HIGH_RISK = frozenset({"critical", "high"})
SNIPPET_REL = "codebase_snippet.py"
CLASSIFIED_REL = "classified_changes.json"
PARSED_STRIPE_REL = Path("parsed_changelogs") / "stripe_node.json"
OUT_REL = "codebase_impact.json"
LOG_REL = Path("llm_logs") / "stage2_stripe_impact.jsonl"

STAGE2_SCHEMA_HINT = """
Return a single JSON object with this exact shape (no extra keys at top level):
{
  "functions": [
    {
      "function_name": "<Python function name from the snippet>",
      "affected": <true or false>,
      "breaking_detail": "<if affected: concise explanation tied to changelog/SDK/API; if not: brief reason>",
      "suggested_fix_summary": "<if affected: concrete mitigation; if not: empty string>",
      "related_entry_ids": ["<only entry_ids from the provided high-risk list that apply; may be empty>"]
    }
  ]
}

Rules:
- Reason at function level: for each Python function in APPLICATION_CODE, decide if the listed Stripe changes would break or require changes to that function's behavior, types, or assumptions.
- Include exactly one object per Python function defined in APPLICATION_CODE (same names as `def`).
- related_entry_ids must be a subset of the entry_id values provided under HIGH_RISK_STRIPE_CLASSIFICATIONS (use those strings exactly).
- The changelog text is from the Stripe Node.js SDK; infer Stripe API / cross-SDK impacts relevant to the Python `stripe` integration shown.
"""


def _root() -> Path:
    return Path(__file__).resolve().parent


def _filter_high_risk_stripe(classified: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for src in classified.get("sources") or []:
        if src.get("source_id") != STRIPE_SOURCE_ID:
            continue
        for row in src.get("classifications") or []:
            if row.get("breaking_risk") in HIGH_RISK:
                out.append(dict(row))
    return out


def _enrich_with_parsed(rows: list[dict[str, Any]], parsed_path: Path) -> list[dict[str, Any]]:
    if not parsed_path.is_file():
        return [{"classification": r} for r in rows]
    bundle = json.loads(parsed_path.read_text(encoding="utf-8"))
    by_id: dict[str, dict[str, Any]] = {}
    for e in bundle.get("entries") or []:
        if isinstance(e, dict) and e.get("entry_id"):
            by_id[str(e["entry_id"])] = e
    enriched: list[dict[str, Any]] = []
    for r in rows:
        eid = str(r.get("entry_id", ""))
        base = {"classification": r}
        if eid in by_id:
            pe = by_id[eid]
            base["changelog_entry"] = {
                "entry_id": pe.get("entry_id"),
                "version_or_date": pe.get("version_or_date"),
                "published_at": pe.get("published_at"),
                "change_title": pe.get("change_title"),
                "change_body": pe.get("change_body"),
            }
        enriched.append(base)
    return enriched


def _parse_python_function_names(snippet: str) -> list[str]:
    import re

    names: list[str] = []
    for m in re.finditer(r"^def\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*\(", snippet, re.MULTILINE):
        names.append(m.group(1))
    return names


def _build_prompt(
    *,
    high_risk_payload: list[dict[str, Any]],
    application_code: str,
    expected_functions: list[str],
) -> str:
    return (
        "Task: Stripe-only codebase impact analysis.\n\n"
        "Analyze how the following HIGH_RISK_STRIPE_CLASSIFICATIONS (and their changelog text) "
        "could affect the Python application code that uses the official Stripe Python library (`stripe`).\n\n"
        "INSTRUCTION: Reason at function level. For each function listed under EXPECTED_FUNCTIONS, "
        "produce one JSON object in the `functions` array following the schema below.\n\n"
        + STAGE2_SCHEMA_HINT
        + "\nEXPECTED_FUNCTIONS (you must emit exactly one row per name, in this order):\n"
        + json.dumps(expected_functions, indent=2)
        + "\n\nHIGH_RISK_STRIPE_CLASSIFICATIONS:\n"
        + json.dumps(high_risk_payload, indent=2, ensure_ascii=False)
        + "\n\nAPPLICATION_CODE (Python):\n```python\n"
        + application_code
        + "\n```\n"
    )


def _validate_functions(
    data: dict[str, Any], expected: list[str]
) -> list[dict[str, Any]]:
    rows = data.get("functions")
    if not isinstance(rows, list):
        raise ValueError("model response missing functions array")
    by_name = {str(r.get("function_name")): r for r in rows if isinstance(r, dict)}
    out: list[dict[str, Any]] = []
    for name in expected:
        if name not in by_name:
            raise ValueError(f"model response missing function_name {name!r}")
        row = by_name[name]
        for k in ("function_name", "affected", "breaking_detail", "suggested_fix_summary", "related_entry_ids"):
            if k not in row:
                raise ValueError(f"row for {name!r} missing key {k!r}")
        if not isinstance(row["related_entry_ids"], list):
            raise ValueError(f"related_entry_ids for {name!r} must be a list")
        out.append(row)
    return out


def run_stage2_stripe_impact(
    *,
    root: Path | None = None,
    classified_path: Path | None = None,
    snippet_path: Path | None = None,
    parsed_stripe_path: Path | None = None,
    out_path: Path | None = None,
    log_path: Path | None = None,
    model_name: str | None = None,
) -> dict[str, Any]:
    base = root or _root()
    _load_env_file(base / ".env")
    classified_p = classified_path or (base / CLASSIFIED_REL)
    snippet_p = snippet_path or (base / SNIPPET_REL)
    parsed_p = parsed_stripe_path or (base / PARSED_STRIPE_REL)
    out_p = out_path or (base / OUT_REL)
    log_p = log_path or (base / LOG_REL)

    classified = json.loads(classified_p.read_text(encoding="utf-8"))
    high_rows = _filter_high_risk_stripe(classified)
    snippet_text = snippet_p.read_text(encoding="utf-8")
    expected = _parse_python_function_names(snippet_text)

    if not high_rows:
        doc: dict[str, Any] = {
            "stage": "CODEBASE_IMPACT",
            "scope": "stripe",
            "generated_at": _utc_now_iso(),
            "model": None,
            "high_risk_stripe_entries": [],
            "functions": [],
            "explanation": (
                "No Stripe changelog entries in classified_changes.json were classified with "
                "breaking_risk 'critical' or 'high'; no LLM impact call was made."
            ),
        }
        out_p.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return doc

    enriched = _enrich_with_parsed(high_rows, parsed_p)
    model = model_name or os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
    prompt = _build_prompt(
        high_risk_payload=enriched,
        application_code=snippet_text,
        expected_functions=expected,
    )
    prompt_hash = _sha256_text(prompt)
    t0 = time.perf_counter()
    raw_text, data = _gemini_generate_json(model_name=model, prompt=prompt)
    allowed_ids = {str(r.get("entry_id")) for r in high_rows if r.get("entry_id")}
    validated = _validate_functions(data, expected)
    for row in validated:
        for rid in row["related_entry_ids"]:
            if str(rid) not in allowed_ids:
                raise ValueError(
                    f"Invalid related_entry_id {rid!r} not in high-risk set {allowed_ids}"
                )

    doc = {
        "stage": "CODEBASE_IMPACT",
        "scope": "stripe",
        "generated_at": _utc_now_iso(),
        "model": model,
        "high_risk_stripe_entries": [r.get("entry_id") for r in high_rows],
        "functions": validated,
    }
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    _append_jsonl(
        log_p,
        {
            "stage": "STAGE2_STRIPE_IMPACT",
            "timestamp": _utc_now_iso(),
            "model": model,
            "ok": True,
            "duration_ms": int((time.perf_counter() - t0) * 1000),
            "prompt_sha256": prompt_hash,
            "prompt_chars": len(prompt),
            "response_chars": len(raw_text),
            "high_risk_count": len(high_rows),
        },
    )
    return doc


if __name__ == "__main__":
    run_stage2_stripe_impact()
    print("Stage 2 Stripe impact complete. See codebase_impact.json and llm_logs/stage2_stripe_impact.jsonl")
