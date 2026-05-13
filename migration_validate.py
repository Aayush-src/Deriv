"""
Stage 5 (artifact): extract **After:** Python blocks from migration_guides.md,
validate with ast.parse + compile(), write migration_validation.json.

Invalid blocks are flagged; ready_to_apply is false so consumers do not treat
them as safe to paste without review.
"""

from __future__ import annotations

import ast
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
MD_REL = "migration_guides.md"
OUT_REL = "migration_validation.json"

SECTION_HEADER = re.compile(r"^## `([^`]+)`\s*$", re.MULTILINE)
FENCE_PYTHON = re.compile(
    r"```python\s*\n(.*?)```",
    re.DOTALL | re.IGNORECASE,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _split_function_sections(markdown: str) -> list[tuple[str, str]]:
    """Return [(function_name, section_body_including_header_line), ...]."""
    parts = SECTION_HEADER.split(markdown)
    out: list[tuple[str, str]] = []
    if len(parts) < 3:
        return out
    preamble, *rest = parts
    for i in range(0, len(rest), 2):
        if i + 1 >= len(rest):
            break
        name, body = rest[i], rest[i + 1]
        out.append((name.strip(), body))
    return out


def _extract_fence_after_section(section_body: str) -> str | None:
    """First ```python ... ``` after **After:** within this section."""
    after_mark = section_body.find("**After:**")
    if after_mark == -1:
        return None
    tail = section_body[after_mark:]
    m = FENCE_PYTHON.search(tail)
    if not m:
        return None
    return m.group(1).strip("\n")


def _extract_fence_before_section(section_body: str) -> str | None:
    before_mark = section_body.find("**Before:**")
    if before_mark == -1:
        return None
    after_mark = section_body.find("**After:**", before_mark + 1)
    window = (
        section_body[before_mark:after_mark]
        if after_mark != -1
        else section_body[before_mark:]
    )
    m = FENCE_PYTHON.search(window)
    if not m:
        return None
    return m.group(1).strip("\n")


def _function_name_in_code(code: str) -> str | None:
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            return node.name
    return None


def validate_after_code(
    *,
    function_name: str,
    after_code: str,
) -> dict[str, Any]:
    """Deterministic validation: AST parse + compile."""
    err: str | None = None
    ast_ok = False
    compile_ok = False
    name_mismatch: str | None = None

    try:
        ast.parse(after_code, filename=f"<after:{function_name}>")
        ast_ok = True
    except SyntaxError as e:
        err = f"SyntaxError: {e.msg} (line {e.lineno})"

    if ast_ok:
        try:
            compile(after_code, f"<after:{function_name}>", "exec", dont_inherit=True, optimize=0)
            compile_ok = True
        except SyntaxError as e:
            err = f"compile SyntaxError: {e.msg} (line {e.lineno})"
            ast_ok = False
        except Exception as e:  # noqa: BLE001
            err = f"compile error: {type(e).__name__}: {e}"

    inferred = _function_name_in_code(after_code) if ast_ok else None
    if inferred is not None and inferred != function_name:
        name_mismatch = f"top-level def is {inferred!r}, section header is {function_name!r}"

    ready = ast_ok and compile_ok and name_mismatch is None
    return {
        "function_name": function_name,
        "after_code": after_code,
        "ast_valid": ast_ok,
        "compile_valid": compile_ok,
        "error": err,
        "name_mismatch": name_mismatch,
        "ready_to_apply": ready,
    }


def _snippet_function_defs(snippet_path: Path) -> dict[str, str] | None:
    if not snippet_path.is_file():
        return None
    try:
        text = snippet_path.read_text(encoding="utf-8")
        tree = ast.parse(text)
    except (OSError, SyntaxError):
        return None
    lines = text.splitlines(keepends=True)
    out: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.end_lineno is not None:
            out[node.name] = "".join(lines[node.lineno - 1 : node.end_lineno])
    return out


def extract_and_validate_from_markdown(
    markdown: str,
    *,
    snippet_defs: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    sections = _split_function_sections(markdown)
    if not sections:
        return rows
    for fn, body in sections:
        after = _extract_fence_after_section(body)
        before = _extract_fence_before_section(body)
        if after is None:
            rows.append(
                {
                    "function_name": fn,
                    "after_code": "",
                    "before_code": before or "",
                    "ast_valid": False,
                    "compile_valid": False,
                    "error": "No **After:** ```python fenced block found in this section",
                    "name_mismatch": None,
                    "ready_to_apply": False,
                    "before_matches_codebase_snippet": None,
                }
            )
            continue
        rec = validate_after_code(function_name=fn, after_code=after)
        rec["before_code"] = before or ""
        if snippet_defs is not None and before and fn in snippet_defs:
            rec["before_matches_codebase_snippet"] = _norm_ws(
                before
            ) == _norm_ws(snippet_defs[fn])
        else:
            rec["before_matches_codebase_snippet"] = None
        if rec.get("before_matches_codebase_snippet") is False:
            rec["ready_to_apply"] = False
            rec["integrity_warnings"] = [
                "Before fence does not match codebase_snippet.py for this function (normalized compare)."
            ]
        rows.append(rec)
    return rows


def _norm_ws(code: str) -> str:
    return "\n".join(line.rstrip() for line in code.strip().splitlines()).strip()


def build_validation_document(
    *,
    markdown_path: Path,
    migrations: list[dict[str, Any]],
    generated_at_iso: str,
) -> dict[str, Any]:
    all_syntax_valid = all(m.get("ast_valid") and m.get("compile_valid") for m in migrations)
    any_ready = any(m.get("ready_to_apply") for m in migrations)
    return {
        "generated_at": generated_at_iso,
        "source_markdown": str(markdown_path.as_posix()),
        "all_syntax_valid": all_syntax_valid,
        "syntax_valid": all_syntax_valid,
        "any_ready_to_apply": any_ready,
        "migrations": migrations,
    }


def run_migration_validation(
    *,
    root: Path | None = None,
    md_path: Path | None = None,
    out_path: Path | None = None,
    generated_at_iso: str | None = None,
) -> dict[str, Any]:
    base = root or ROOT
    md_p = md_path or (base / MD_REL)
    out_p = out_path or (base / OUT_REL)
    ts = generated_at_iso or _utc_now_iso()
    if not md_p.is_file():
        doc = {
            "generated_at": ts,
            "source_markdown": str(md_p.as_posix()),
            "all_syntax_valid": True,
            "syntax_valid": True,
            "any_ready_to_apply": False,
            "migrations": [],
            "note": f"missing markdown file: {md_p}",
        }
        out_p.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return doc

    text = md_p.read_text(encoding="utf-8")
    if "no migration guides were generated" in text.lower() or "no functions" in text.lower():
        doc = {
            "generated_at": ts,
            "source_markdown": str(md_p.as_posix()),
            "all_syntax_valid": True,
            "syntax_valid": True,
            "any_ready_to_apply": False,
            "migrations": [],
            "note": "migration_guides.md indicates no generated migrations to validate",
        }
        out_p.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return doc

    migrations = extract_and_validate_from_markdown(
        text,
        snippet_defs=_snippet_function_defs(base / "codebase_snippet.py"),
    )
    doc = build_validation_document(
        markdown_path=md_p,
        migrations=migrations,
        generated_at_iso=ts,
    )
    out_p.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return doc


if __name__ == "__main__":
    run_migration_validation()
    print(f"Wrote {OUT_REL}")
