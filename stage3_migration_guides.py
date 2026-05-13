"""
Stage 3: migration guide markdown from Stage 2 affected functions.

One structured Gemini call when there is at least one affected function;
otherwise writes migration_guides.md without calling the LLM.
"""

from __future__ import annotations

import ast
import json
import os
import textwrap
import time
from pathlib import Path
from typing import Any

from migration_validate import run_migration_validation
from stage1_classify import (
    _append_jsonl,
    _gemini_generate_json,
    _load_env_file,
    _sha256_text,
    _utc_now_iso,
)

ROOT = Path(__file__).resolve().parent
IMPACT_REL = "codebase_impact.json"
SNIPPET_REL = "codebase_snippet.py"
OUT_REL = "migration_guides.md"
LOG_REL = Path("llm_logs") / "stage3_migration_guides.jsonl"


def _extract_function_defs(source: str) -> dict[str, str]:
    tree = ast.parse(source)
    lines = source.splitlines(keepends=True)
    out: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.end_lineno is not None:
            chunk = "".join(lines[node.lineno - 1 : node.end_lineno])
            out[node.name] = chunk
    return out


def _validate_python_fragment(code: str) -> None:
    compile(code, "<after_code>", "exec", dont_inherit=True, optimize=0)


def _build_stage3_prompt(payload: list[dict[str, Any]]) -> str:
    return textwrap.dedent(
        """
        Task: produce corrected Python implementations for each listed function.

        For every item in AFFECTED_FUNCTIONS, output one object in `guides` with:
        - function_name: exact match from input
        - after_code: a single syntactically valid Python function definition (full `def ...` block)
          that replaces the current implementation to address the breaking changes described.
          Use the same function name and compatible signature unless a change is required.
          Do not include module-level imports inside the function unless necessary; prefer unchanged imports at file level.
        - why_one_sentence: exactly one sentence explaining why the change is necessary (Stripe/API/SDK context).

        Return JSON only:
        {
          "guides": [
            {
              "function_name": "...",
              "after_code": "...",
              "why_one_sentence": "..."
            }
          ]
        }

        Rules:
        - guides must be in the same order as AFFECTED_FUNCTIONS.
        - after_code must compile as Python when executed with `exec` (complete `def` including body).
        - Do not include markdown fences inside JSON strings.
        """
    ).strip() + "\n\nAFFECTED_FUNCTIONS:\n" + json.dumps(
        payload, indent=2, ensure_ascii=False
    )


def _render_markdown(
    *,
    guides: list[dict[str, str]],
    before_by_name: dict[str, str],
    generated_at: str,
    model: str | None,
    impact_generated_at: str | None,
) -> str:
    parts: list[str] = [
        "# Migration guides (Stage 3)",
        "",
        f"Generated at: {generated_at}",
    ]
    if model:
        parts.append(f"Model: {model}")
    if impact_generated_at:
        parts.append(f"Stage 2 input (`codebase_impact.json`): {impact_generated_at}")
    parts.append("")

    for g in guides:
        name = g["function_name"]
        before = before_by_name.get(name, "").rstrip()
        after = g["after_code"].rstrip()
        why = g["why_one_sentence"].strip()
        parts.append(f"## `{name}`")
        parts.append("")
        parts.append(f"**Why:** {why}")
        parts.append("")
        parts.append("**Before:**")
        parts.append("")
        parts.append("```python")
        parts.append(before)
        parts.append("```")
        parts.append("")
        parts.append("**After:**")
        parts.append("")
        parts.append("```python")
        parts.append(after)
        parts.append("```")
        parts.append("")
        parts.append("---")
        parts.append("")

    return "\n".join(parts).rstrip() + "\n"


def run_stage3_migration_guides(
    *,
    root: Path | None = None,
    impact_path: Path | None = None,
    snippet_path: Path | None = None,
    out_path: Path | None = None,
    log_path: Path | None = None,
    model_name: str | None = None,
) -> None:
    base = root or ROOT
    _load_env_file(base / ".env")
    impact_p = impact_path or (base / IMPACT_REL)
    snippet_p = snippet_path or (base / SNIPPET_REL)
    out_p = out_path or (base / OUT_REL)
    log_p = log_path or (base / LOG_REL)

    impact = json.loads(impact_p.read_text(encoding="utf-8"))
    impact_ts = impact.get("generated_at")
    snippet_text = snippet_p.read_text(encoding="utf-8")
    before_by_name = _extract_function_defs(snippet_text)

    rows = impact.get("functions") or []
    affected: list[dict[str, Any]] = [
        r for r in rows if isinstance(r, dict) and r.get("affected") is True
    ]

    if not affected:
        body = (
            "No functions in `codebase_impact.json` have `affected` set to `true`, "
            "so no migration guides were generated and no Stage 3 LLM call was made."
        )
        if impact_ts:
            body += f"\n\nStage 2 file timestamp: `{impact_ts}`."
        md = "\n".join(
            [
                "# Migration guides (Stage 3)",
                "",
                body,
                "",
            ]
        )
        out_p.write_text(md, encoding="utf-8")
        run_migration_validation(root=base, md_path=out_p)
        return

    payload: list[dict[str, Any]] = []
    for r in affected:
        name = str(r.get("function_name", ""))
        if name not in before_by_name:
            raise ValueError(
                f"Affected function {name!r} not found in {snippet_p}"
            )
        payload.append(
            {
                "function_name": name,
                "before_code": before_by_name[name].rstrip(),
                "breaking_detail": r.get("breaking_detail", ""),
                "suggested_fix_summary": r.get("suggested_fix_summary", ""),
                "related_entry_ids": r.get("related_entry_ids") or [],
            }
        )

    model = model_name or os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
    prompt = _build_stage3_prompt(payload)
    prompt_hash = _sha256_text(prompt)
    t0 = time.perf_counter()
    raw_text, data = _gemini_generate_json(model_name=model, prompt=prompt)
    guides_raw = data.get("guides")
    if not isinstance(guides_raw, list) or len(guides_raw) != len(affected):
        raise ValueError("model must return guides array matching affected functions count")

    guides_out: list[dict[str, str]] = []
    for i, exp in enumerate(affected):
        g = guides_raw[i]
        if not isinstance(g, dict):
            raise ValueError(f"guides[{i}] must be an object")
        fn = str(g.get("function_name", ""))
        if fn != str(exp.get("function_name")):
            raise ValueError(
                f"guides[{i}] function_name {fn!r} != expected {exp.get('function_name')!r}"
            )
        after = str(g.get("after_code", ""))
        why = str(g.get("why_one_sentence", ""))
        _validate_python_fragment(after)
        if not why.strip():
            raise ValueError(f"empty why_one_sentence for {fn!r}")
        guides_out.append(
            {"function_name": fn, "after_code": after, "why_one_sentence": why.strip()}
        )

    md = _render_markdown(
        guides=guides_out,
        before_by_name=before_by_name,
        generated_at=_utc_now_iso(),
        model=model,
        impact_generated_at=impact_ts if isinstance(impact_ts, str) else None,
    )
    out_p.write_text(md, encoding="utf-8")

    run_migration_validation(root=base, md_path=out_p)

    log_p.parent.mkdir(parents=True, exist_ok=True)
    _append_jsonl(
        log_p,
        {
            "stage": "STAGE3_MIGRATION_GUIDES",
            "timestamp": _utc_now_iso(),
            "model": model,
            "ok": True,
            "duration_ms": int((time.perf_counter() - t0) * 1000),
            "prompt_sha256": prompt_hash,
            "prompt_chars": len(prompt),
            "response_chars": len(raw_text),
            "affected_count": len(affected),
        },
    )


if __name__ == "__main__":
    run_stage3_migration_guides()
    print("Stage 3 complete. See migration_guides.md")
