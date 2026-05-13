"""
Assemble impact_report.md from existing pipeline artifacts (no LLM).

Reads: changelog_sources.json, parsed_changelogs/*.json, classified_changes.json,
codebase_impact.json, migration_guides.md, migration_validation.json,
and optionally security_alerts.json, version_pinning.md.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from parser import load_changelog_sources

ROOT = Path(__file__).resolve().parent


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _safe_md_cell(s: str, *, max_len: int = 120) -> str:
    t = " ".join(s.split())
    if len(t) > max_len:
        t = t[: max_len - 3] + "..."
    return t.replace("|", "\\|").replace("\n", " ")


def _is_breaking_or_high_risk(row: dict[str, Any]) -> bool:
    br = row.get("breaking_risk")
    if br in ("critical", "high"):
        return True
    if row.get("change_type") == "breaking":
        return True
    return False


def _collect_metrics(root: Path) -> dict[str, Any]:
    sources_cfg = load_changelog_sources(root / "changelog_sources.json")
    parsed_dir = root / "parsed_changelogs"
    parsed_by_source: dict[str, int] = {}
    parsed_total = 0
    for src in sources_cfg:
        p = parsed_dir / f"{src.source_id}.json"
        if not p.is_file():
            parsed_by_source[src.source_id] = 0
            continue
        doc = _read_json(p)
        n = len(doc.get("entries") or []) if isinstance(doc.get("entries"), list) else 0
        parsed_by_source[src.source_id] = n
        parsed_total += n

    classified_path = root / "classified_changes.json"
    classified_total = 0
    breaking_high_rows: list[tuple[str, dict[str, Any]]] = []
    security_rows: list[tuple[str, dict[str, Any]]] = []
    classified_by_source: dict[str, int] = {}

    if classified_path.is_file():
        cdoc = _read_json(classified_path)
        for block in cdoc.get("sources") or []:
            if not isinstance(block, dict):
                continue
            sid = str(block.get("source_id", ""))
            cl = block.get("classifications") or []
            if not isinstance(cl, list):
                continue
            classified_by_source[sid] = len(cl)
            classified_total += len(cl)
            for row in cl:
                if not isinstance(row, dict):
                    continue
                if _is_breaking_or_high_risk(row):
                    breaking_high_rows.append((sid, row))
                if row.get("change_type") == "security":
                    security_rows.append((sid, row))

    impact_path = root / "codebase_impact.json"
    affected_fn_count = 0
    impact_doc: dict[str, Any] | None = None
    if impact_path.is_file():
        impact_doc = _read_json(impact_path)
        for fn in impact_doc.get("functions") or []:
            if isinstance(fn, dict) and fn.get("affected") is True:
                affected_fn_count += 1

    mv_path = root / "migration_validation.json"
    migration_ready = 0
    migration_total = 0
    if mv_path.is_file():
        mv = _read_json(mv_path)
        migs = mv.get("migrations") or []
        if isinstance(migs, list):
            migration_total = len(migs)
            migration_ready = sum(
                1 for m in migs if isinstance(m, dict) and m.get("ready_to_apply") is True
            )

    return {
        "sources_cfg": sources_cfg,
        "parsed_total": parsed_total,
        "parsed_by_source": parsed_by_source,
        "classified_total": classified_total,
        "classified_by_source": classified_by_source,
        "breaking_or_high_risk_count": len(breaking_high_rows),
        "breaking_high_rows": breaking_high_rows,
        "security_rows": security_rows,
        "affected_fn_count": affected_fn_count,
        "impact_doc": impact_doc,
        "migration_total": migration_total,
        "migration_ready": migration_ready,
    }


def _section_breaking_by_source(metrics: dict[str, Any]) -> str:
    rows = metrics["breaking_high_rows"]
    if not rows:
        return "_No entries were classified as `breaking` or with `breaking_risk` of `high` or `critical`._\n"

    by: dict[str, list[dict[str, Any]]] = {}
    for sid, row in rows:
        by.setdefault(sid, []).append(row)

    parts: list[str] = []
    for sid, items in sorted(by.items()):
        parts.append(f"### `{sid}`\n")
        parts.append("| entry_id | change_type | breaking_risk | Rationale (excerpt) |")
        parts.append("| --- | --- | --- | --- |")
        for row in items:
            parts.append(
                "| "
                + " | ".join(
                    [
                        _safe_md_cell(str(row.get("entry_id", ""))),
                        _safe_md_cell(str(row.get("change_type", ""))),
                        _safe_md_cell(str(row.get("breaking_risk", ""))),
                        _safe_md_cell(str(row.get("rationale", ""))),
                    ]
                )
                + " |"
            )
        parts.append("")
    return "\n".join(parts)


def _section_codebase_impact(doc: dict[str, Any] | None) -> str:
    if not doc:
        return "_`codebase_impact.json` was not found._\n"
    lines: list[str] = []
    lines.append(
        f"- **Scope:** `{doc.get('scope', 'n/a')}`  \n"
        f"- **Generated:** `{doc.get('generated_at', 'n/a')}`  \n"
        f"- **Model:** `{doc.get('model', 'n/a')}`\n"
    )
    hrs = doc.get("high_risk_stripe_entries")
    if isinstance(hrs, list) and hrs:
        lines.append(f"- **High-risk Stripe entry ids (Stage 2 input):** {', '.join(map(str, hrs))}\n")
    lines.append("\n| function | affected | related_entry_ids | Summary |")
    lines.append("| --- | --- | --- | --- |")
    for fn in doc.get("functions") or []:
        if not isinstance(fn, dict):
            continue
        rel = fn.get("related_entry_ids") or []
        rel_s = ", ".join(map(str, rel)) if isinstance(rel, list) else ""
        summ = str(fn.get("suggested_fix_summary") or fn.get("breaking_detail", ""))[:200]
        lines.append(
            "| "
            + " | ".join(
                [
                    _safe_md_cell(str(fn.get("function_name", ""))),
                    str(fn.get("affected")),
                    _safe_md_cell(rel_s, max_len=80),
                    _safe_md_cell(summ, max_len=160),
                ]
            )
            + " |"
        )
    lines.append("")
    return "\n".join(lines)


def _section_migration_guides(root: Path, metrics: dict[str, Any]) -> str:
    mg = root / "migration_guides.md"
    if not mg.is_file():
        return "_`migration_guides.md` not found._\n"
    full = mg.read_text(encoding="utf-8").strip()
    plines = full.splitlines()
    preview = "\n".join(plines[:25])
    if len(plines) > 25:
        preview += "\n\n_(truncated; see `migration_guides.md` for full content.)_"
    return (
        f"- **Validation:** {metrics['migration_ready']}/{metrics['migration_total']} migration block(s) "
        f"marked `ready_to_apply` in `migration_validation.json`.\n\n"
        "```markdown\n"
        + preview
        + "\n```\n"
    )


def _section_unaffected_sources(metrics: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append(
        "- **Stage 2 scope:** This run’s codebase impact analysis is **Stripe-only** "
        "(`codebase_impact.json` scope). Other configured changelog sources are not "
        "evaluated against `codebase_snippet.py` in Stage 2.\n"
    )
    for src in metrics["sources_cfg"]:
        if src.source_id == "stripe_node":
            continue
        n = metrics["parsed_by_source"].get(src.source_id, 0)
        lines.append(
            f"- **`{src.source_id}`** ({src.name}): {n} parsed entr(y/ies) in the 90-day window; "
            "no Stripe Stage 2 function-level impact (by design).\n"
        )
    doc = metrics.get("impact_doc")
    if isinstance(doc, dict):
        unaffected = [
            str(f.get("function_name"))
            for f in doc.get("functions") or []
            if isinstance(f, dict) and f.get("affected") is not True
        ]
        if unaffected:
            lines.append(
                "\n**Functions analyzed but not marked affected:** "
                + ", ".join(f"`{n}`" for n in unaffected)
                + "\n"
            )
    return "\n".join(lines)


def _section_security(root: Path, metrics: dict[str, Any]) -> str:
    path = root / "security_alerts.json"
    if path.is_file():
        try:
            doc = _read_json(path)
            n = len(doc.get("alerts") or []) if isinstance(doc.get("alerts"), list) else 0
            return f"`security_alerts.json` present with **{n}** alert(s). See that file for details.\n"
        except (json.JSONDecodeError, OSError) as e:
            return f"_Could not read security_alerts.json: {e}_\n"
    if metrics["security_rows"]:
        return (
            "_Classifications include `change_type: security`, but `security_alerts.json` "
            "was not found. Generate `security_alerts.json` for escalation artifacts._\n"
        )
    return "_No `change_type: security` entries in `classified_changes.json` for this run._\n"


def _section_version_pinning(root: Path) -> str:
    p = root / "version_pinning.md"
    if not p.is_file():
        return "_`version_pinning.md` was not produced for this run (optional / not attempted)._\n"
    txt = p.read_text(encoding="utf-8").strip()
    if len(txt) < 400:
        return txt + "\n"
    return txt[:400] + "\n\n_(truncated; see `version_pinning.md`.)_\n"


def build_impact_report_md(root: Path, *, generated_at: str | None = None) -> str:
    root = root.resolve()
    ts = generated_at or _utc_now_iso()
    m = _collect_metrics(root)

    parsed_total = m["parsed_total"]
    classified_total = m["classified_total"]
    brk_n = m["breaking_or_high_risk_count"]
    aff_n = m["affected_fn_count"]

    lines: list[str] = [
        "# Developer impact report",
        "",
        f"_Generated: `{ts}` (assembled from on-disk artifacts by `impact_report.py`)_",
        "",
        "## Executive Summary",
        "",
        "| Metric | Value |",
        "| --- | ---: |",
        f"| Total changelog entries in `parsed_changelogs/` (persisted **after** the 90-day filter at parse time) | **{parsed_total}** |",
        f"| Entries classified in Stage 1 (`classified_changes.json`) | **{classified_total}** |",
        f"| Classifications flagged **breaking** or **high/critical** risk | **{brk_n}** |",
        f"| Functions marked **affected** in Stage 2 (`codebase_impact.json`) | **{aff_n}** |",
        "",
        "Notes:",
        "",
        "- **Ingestion vs filter:** Parsed JSON only contains rows kept after the 90-day cutoff; "
        "older changelog rows are discarded before Stage 1 in this pipeline, so the first row "
        "in the table above is both \"retained\" and \"recent\" relative to that filter.",
        "",
    ]
    if parsed_total != classified_total:
        lines.append(
            f"- **Reconciliation:** Parsed entry count ({parsed_total}) differs from classified "
            f"count ({classified_total}); verify all sources completed Stage 1 successfully.\n"
        )

    lines.extend(
        [
            "## Breaking Changes by Source",
            "",
            _section_breaking_by_source(m),
            "## Codebase Impact",
            "",
            _section_codebase_impact(m.get("impact_doc")),
            "## Migration Guides",
            "",
            _section_migration_guides(root, m),
            "## Unaffected Sources",
            "",
            _section_unaffected_sources(m),
            "## Security Alerts, if any",
            "",
            _section_security(root, m),
            "## Version Pinning Recommendation, if attempted",
            "",
            _section_version_pinning(root),
        ]
    )
    return "\n".join(lines).rstrip() + "\n"


def run_impact_report(*, root: Path | None = None, out_path: Path | None = None) -> Path:
    base = root or ROOT
    out = out_path or (base / "impact_report.md")
    out.write_text(build_impact_report_md(base), encoding="utf-8")
    return out


if __name__ == "__main__":
    p = run_impact_report()
    print(f"Wrote {p}")
