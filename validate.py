"""
Validate pipeline artifacts for the changelog → classification → impact → migration flow.

Usage:
  python validate.py [--root PATH] [--create-missing]

Exit code 0 on success, 1 on errors (warnings printed but do not fail alone).
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from parser import load_changelog_sources
from taxonomy import BREAKING_RISKS, CHANGE_TYPES

ROOT = Path(__file__).resolve().parent

# --- Required artifact paths (relative to root) ---
REQUIRED_FILES = (
    "changelog_sources.json",
    "codebase_snippet.py",
    "classified_changes.json",
    "codebase_impact.json",
    "migration_guides.md",
    "migration_validation.json",
    "impact_report.md",
    "llm_calls.jsonl",
)

PARSED_DIR = "parsed_changelogs"

# Canonical LLM log record (per spec)
LLM_LOG_KEYS = frozenset(
    {
        "stage",
        "source_id",
        "entry_ids",
        "timestamp",
        "provider",
        "model",
        "prompt_hash",
        "input_artifacts",
        "output_artifact",
    }
)

IMPACT_REPORT_SECTIONS = (
    "executive summary",
    "breaking changes by source",
    "codebase impact",
    "migration guides",
    "unaffected sources",
    "security alerts",
    "version pinning recommendation",
)

STATUS_GREEN = "\033[32m"
STATUS_RED = "\033[31m"
STATUS_RESET = "\033[0m"

ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ISO_TS_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)


class ValidationResult:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.warnings: list[str] = []

    def err(self, msg: str) -> None:
        self.errors.append(msg)

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)

    @property
    def ok(self) -> bool:
        return not self.errors


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError as e:
            raise ValueError(f"{path}: invalid JSON on line {i}: {e}") from e
    return rows


def _parse_iso_date(s: str) -> date:
    return date.fromisoformat(s[:10])


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _status_mark(present: bool) -> str:
    symbol = "✅" if present else "❌"
    fallback = "OK" if present else "MISSING"
    encoding = sys.stdout.encoding or "utf-8"
    try:
        symbol.encode(encoding)
    except UnicodeEncodeError:
        symbol = fallback
    color = STATUS_GREEN if present else STATUS_RED
    if not sys.stdout.isatty():
        return symbol
    return f"{color}{symbol}{STATUS_RESET}"


def _configured_source_ids(root: Path) -> list[str]:
    path = root / "changelog_sources.json"
    if not path.is_file():
        return []
    try:
        data = _read_json(path)
    except (json.JSONDecodeError, OSError):
        return []
    sources = data.get("sources")
    if not isinstance(sources, list):
        return []
    ids: list[str] = []
    for source in sources:
        if not isinstance(source, dict):
            continue
        sid = source.get("source_id")
        if isinstance(sid, str) and sid:
            ids.append(sid)
    return ids


def _artifact_presence(root: Path, source_ids: list[str] | None = None) -> list[tuple[str, bool]]:
    items = [(rel, (root / rel).is_file()) for rel in REQUIRED_FILES]
    parsed_root = root / PARSED_DIR
    items.append((f"{PARSED_DIR}/", parsed_root.is_dir()))
    for sid in source_ids or []:
        items.append((f"{PARSED_DIR}/{sid}.json", (parsed_root / f"{sid}.json").is_file()))
    return items


def _print_artifact_presence(root: Path) -> list[str]:
    source_ids = _configured_source_ids(root)
    statuses = _artifact_presence(root, source_ids)
    missing = [name for name, present in statuses if not present]
    print("Artifact files:")
    for name, present in statuses:
        print(f"  {name} {_status_mark(present)}")
    return missing


def _dummy_changelog_sources() -> str:
    return json.dumps(
        {
            "sources": [
                {
                    "source_id": "dummy_source",
                    "name": "Dummy Source",
                    "url": "https://example.com/changelog",
                    "format": "json",
                }
            ]
        },
        indent=2,
    ) + "\n"


def _dummy_classified_changes(source_ids: list[str], generated_at: str) -> str:
    return json.dumps(
        {
            "generated_at": generated_at,
            "sources": [{"source_id": sid, "classifications": []} for sid in source_ids],
        },
        indent=2,
    ) + "\n"


def _dummy_codebase_impact() -> str:
    return json.dumps(
        {
            "functions": [],
            "high_risk_stripe_entries": [],
            "explanation": "Dummy placeholder generated because the artifact was missing.",
        },
        indent=2,
    ) + "\n"


def _dummy_migration_validation(generated_at: str, root: Path) -> str:
    return json.dumps(
        {
            "generated_at": generated_at,
            "source_markdown": str((root / "migration_guides.md").as_posix()),
            "all_syntax_valid": True,
            "syntax_valid": True,
            "any_ready_to_apply": False,
            "migrations": [],
            "note": "Dummy placeholder generated because the artifact was missing.",
        },
        indent=2,
    ) + "\n"


def _dummy_impact_report() -> str:
    sections = "\n\n".join(
        f"## {section.title()}\n\nDummy placeholder generated because the artifact was missing."
        for section in IMPACT_REPORT_SECTIONS
    )
    return f"# Impact Report\n\n{sections}\n"


def _dummy_llm_calls(source_ids: list[str], generated_at: str) -> str:
    rows: list[dict[str, Any]] = []
    for sid in source_ids:
        rows.append(
            {
                "stage": "STAGE1_CLASSIFICATION",
                "source_id": sid,
                "entry_ids": [],
                "timestamp": generated_at,
                "provider": "dummy",
                "model": None,
                "prompt_hash": "dummy-placeholder",
                "input_artifacts": [f"{PARSED_DIR}/{sid}.json"],
                "output_artifact": "classified_changes.json",
            }
        )
    rows.extend(
        [
            {
                "stage": "STAGE2_CODEBASE_IMPACT",
                "source_id": None,
                "entry_ids": [],
                "timestamp": generated_at,
                "provider": "dummy",
                "model": None,
                "prompt_hash": "dummy-placeholder",
                "input_artifacts": ["classified_changes.json", "codebase_snippet.py"],
                "output_artifact": "codebase_impact.json",
            },
            {
                "stage": "STAGE3_MIGRATION",
                "source_id": None,
                "entry_ids": [],
                "timestamp": generated_at,
                "provider": "dummy",
                "model": None,
                "prompt_hash": "dummy-placeholder",
                "input_artifacts": ["codebase_impact.json", "migration_guides.md"],
                "output_artifact": "migration_validation.json",
            },
        ]
    )
    return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)


def _dummy_content_for(rel: str, source_ids: list[str], generated_at: str, root: Path) -> str:
    if rel == "changelog_sources.json":
        return _dummy_changelog_sources()
    if rel == "codebase_snippet.py":
        return "# Dummy placeholder generated because the artifact was missing.\n"
    if rel == "classified_changes.json":
        return _dummy_classified_changes(source_ids, generated_at)
    if rel == "codebase_impact.json":
        return _dummy_codebase_impact()
    if rel == "migration_guides.md":
        return "No migration guides were generated because this is a dummy placeholder.\n"
    if rel == "migration_validation.json":
        return _dummy_migration_validation(generated_at, root)
    if rel == "impact_report.md":
        return _dummy_impact_report()
    if rel == "llm_calls.jsonl":
        return _dummy_llm_calls(source_ids, generated_at)
    raise ValueError(f"No dummy content configured for {rel}")


def _create_missing_dummy_artifacts(root: Path) -> list[Path]:
    root = root.resolve()
    generated_at = _utc_now_iso()
    created: list[Path] = []

    changelog_sources = root / "changelog_sources.json"
    if not changelog_sources.is_file():
        changelog_sources.write_text(_dummy_changelog_sources(), encoding="utf-8")
        created.append(changelog_sources)

    source_ids = _configured_source_ids(root) or ["dummy_source"]
    for rel in REQUIRED_FILES:
        path = root / rel
        if path.is_file():
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_dummy_content_for(rel, source_ids, generated_at, root), encoding="utf-8")
        created.append(path)

    parsed_root = root / PARSED_DIR
    if not parsed_root.is_dir():
        parsed_root.mkdir(parents=True, exist_ok=True)
    for sid in source_ids:
        path = parsed_root / f"{sid}.json"
        if path.is_file():
            continue
        payload = {
            "source_id": sid,
            "entries": [],
            "reason": "Dummy placeholder with no entries in the last 90 days.",
        }
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        created.append(path)
    return created


def _parse_ref_date_from_classified(doc: dict[str, Any]) -> date | None:
    ga = doc.get("generated_at")
    if isinstance(ga, str) and len(ga) >= 10:
        try:
            return _parse_iso_date(ga)
        except ValueError:
            return None
    return None


def _norm_heading(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def _validate_changelog_sources(vr: ValidationResult, root: Path) -> list[str]:
    path = root / "changelog_sources.json"
    if not path.is_file():
        vr.err(f"Missing required file: {path}")
        return []
    try:
        data = _read_json(path)
    except (json.JSONDecodeError, OSError) as e:
        vr.err(f"changelog_sources.json: invalid or unreadable: {e}")
        return []
    sources = data.get("sources")
    if not isinstance(sources, list) or not sources:
        vr.err("changelog_sources.json: 'sources' must be a non-empty array")
        return []
    ids: list[str] = []
    for i, s in enumerate(sources):
        if not isinstance(s, dict):
            vr.err(f"changelog_sources.json: sources[{i}] must be an object")
            continue
        for key in ("source_id", "name", "url", "format"):
            if key not in s:
                vr.err(f"changelog_sources.json: sources[{i}] missing {key!r}")
        sid = s.get("source_id")
        if isinstance(sid, str):
            ids.append(sid)
    return ids


def _validate_parsed_changelogs(
    vr: ValidationResult,
    root: Path,
    source_ids: list[str],
    *,
    filter_ref: date | None,
) -> dict[str, set[str]]:
    """Return map source_id -> set(entry_id) for cross-checks."""
    parsed_root = root / PARSED_DIR
    if not parsed_root.is_dir():
        vr.err(f"Missing directory: {parsed_root}")
        return {}
    entry_ids_by_source: dict[str, set[str]] = {}
    required_entry_keys = (
        "entry_id",
        "source_id",
        "source",
        "version_or_date",
        "published_at",
        "change_title",
        "change_body",
    )
    cutoff: date | None = None
    if filter_ref is not None:
        cutoff = filter_ref - timedelta(days=90)

    for sid in source_ids:
        p = parsed_root / f"{sid}.json"
        if not p.is_file():
            vr.err(f"Missing parsed changelog for configured source {sid!r}: {p}")
            continue
        try:
            doc = _read_json(p)
        except (json.JSONDecodeError, OSError) as e:
            vr.err(f"{p}: invalid JSON: {e}")
            continue
        if doc.get("source_id") != sid:
            vr.warn(f"{p}: top-level source_id {doc.get('source_id')!r} != filename source {sid!r}")
        entries = doc.get("entries")
        if not isinstance(entries, list):
            vr.err(f"{p}: 'entries' must be an array")
            continue
        if not entries:
            reason = doc.get("reason")
            if not reason:
                vr.warn(f"{p}: empty entries but no 'reason' field (expected explicit empty reason)")
            elif "90" not in str(reason) and "last" not in str(reason).lower():
                vr.warn(f"{p}: empty entries reason may not reference 90-day window: {reason!r}")
            entry_ids_by_source[sid] = set()
            continue
        ids: set[str] = set()
        for j, ent in enumerate(entries):
            ctx = f"{p} entries[{j}]"
            if not isinstance(ent, dict):
                vr.err(f"{ctx}: must be an object")
                continue
            for k in required_entry_keys:
                if k not in ent:
                    vr.err(f"{ctx}: missing required key {k!r}")
            if "change_type_raw" not in ent:
                vr.err(f"{ctx}: missing change_type_raw (use null if unknown)")
            eid = ent.get("entry_id")
            if isinstance(eid, str) and eid in ids:
                vr.err(f"{ctx}: duplicate entry_id {eid!r}")
            if isinstance(eid, str):
                ids.add(eid)
            pa = ent.get("published_at")
            if pa is not None and pa != "":
                if not isinstance(pa, str) or not ISO_DATE_RE.match(pa):
                    vr.err(f"{ctx}: published_at must be null or ISO date YYYY-MM-DD, got {pa!r}")
                elif cutoff is not None:
                    try:
                        pd = _parse_iso_date(pa)
                        if pd < cutoff:
                            vr.err(
                                f"{ctx}: published_at {pa!r} is before 90-day cutoff "
                                f"({cutoff.isoformat()}) relative to classified reference {filter_ref}"
                            )
                    except ValueError:
                        vr.err(f"{ctx}: invalid published_at date {pa!r}")
        entry_ids_by_source[sid] = ids
    return entry_ids_by_source


def _validate_classified_changes(
    vr: ValidationResult,
    root: Path,
    parsed_ids_by_source: dict[str, set[str]],
) -> dict[str, Any] | None:
    path = root / "classified_changes.json"
    if not path.is_file() or path.stat().st_size == 0:
        vr.err(f"Missing or empty classified_changes.json: {path}")
        return None
    try:
        doc = _read_json(path)
    except (json.JSONDecodeError, OSError) as e:
        vr.err(f"classified_changes.json: invalid: {e}")
        return None
    sources = doc.get("sources")
    if not isinstance(sources, list):
        vr.err("classified_changes.json: 'sources' must be an array")
        return None
    for i, block in enumerate(sources):
        ctx = f"classified_changes.json sources[{i}]"
        if not isinstance(block, dict):
            vr.err(f"{ctx}: must be an object")
            continue
        sid = block.get("source_id")
        cl = block.get("classifications")
        if not isinstance(cl, list):
            vr.err(f"{ctx}: 'classifications' must be an array")
            continue
        expected = parsed_ids_by_source.get(str(sid), set())
        if str(sid) in parsed_ids_by_source:
            if expected and not cl:
                vr.err(f"{ctx}: parsed has entries but classifications array is empty")
            if cl and not expected:
                vr.err(f"{ctx}: parsed has no entries in window but classifications is non-empty")
        got_ids: set[str] = set()
        for j, row in enumerate(cl):
            rctx = f"{ctx} classifications[{j}]"
            if not isinstance(row, dict):
                vr.err(f"{rctx}: must be an object")
                continue
            for k in (
                "entry_id",
                "change_type",
                "breaking_risk",
                "affects_auth",
                "affects_billing",
                "affects_data_model",
                "rationale",
            ):
                if k not in row:
                    vr.err(f"{rctx}: missing {k!r}")
            ct = row.get("change_type")
            br = row.get("breaking_risk")
            if ct not in CHANGE_TYPES:
                vr.err(f"{rctx}: invalid change_type {ct!r} (not in taxonomy)")
            if br not in BREAKING_RISKS:
                vr.err(f"{rctx}: invalid breaking_risk {br!r} (not in taxonomy)")
            for fk in ("affects_auth", "affects_billing", "affects_data_model"):
                if fk in row and not isinstance(row[fk], bool):
                    vr.err(f"{rctx}: {fk} must be boolean")
            eid = row.get("entry_id")
            if isinstance(eid, str):
                got_ids.add(eid)
                if sid in parsed_ids_by_source and eid not in expected:
                    vr.err(
                        f"{rctx}: entry_id {eid!r} not found in parsed_changelogs for source {sid!r}"
                    )
        if sid in parsed_ids_by_source and expected and got_ids != expected:
            missing = expected - got_ids
            extra = got_ids - expected
            if missing or extra:
                vr.err(
                    f"{ctx}: classification entry_id set mismatch vs parsed for {sid!r}: "
                    f"missing={sorted(missing)[:5]}{'...' if len(missing) > 5 else ''} "
                    f"extra={sorted(extra)[:5]}{'...' if len(extra) > 5 else ''}"
                )
    return doc


def _stripe_high_risk_entry_ids(classified_doc: dict[str, Any]) -> set[str]:
    out: set[str] = set()
    for block in classified_doc.get("sources") or []:
        if not isinstance(block, dict):
            continue
        if block.get("source_id") != "stripe_node":
            continue
        for row in block.get("classifications") or []:
            if not isinstance(row, dict):
                continue
            if row.get("breaking_risk") in ("critical", "high"):
                eid = row.get("entry_id")
                if isinstance(eid, str):
                    out.add(eid)
    return out


def _validate_codebase_impact(
    vr: ValidationResult,
    root: Path,
    high_risk_ids: set[str],
) -> tuple[list[dict[str, Any]], bool]:
    path = root / "codebase_impact.json"
    if not path.is_file():
        vr.err(f"Missing codebase_impact.json: {path}")
        return [], False
    try:
        doc = _read_json(path)
    except (json.JSONDecodeError, OSError) as e:
        vr.err(f"codebase_impact.json: invalid: {e}")
        return [], False
    funcs = doc.get("functions")
    if not isinstance(funcs, list):
        vr.err("codebase_impact.json: 'functions' must be an array")
        return [], False
    snippet_path = root / "codebase_snippet.py"
    snippet = snippet_path.read_text(encoding="utf-8") if snippet_path.is_file() else ""
    affected_any = False
    for i, fn in enumerate(funcs):
        ctx = f"codebase_impact.json functions[{i}]"
        if not isinstance(fn, dict):
            vr.err(f"{ctx}: must be an object")
            continue
        for k in (
            "function_name",
            "affected",
            "breaking_detail",
            "suggested_fix_summary",
            "related_entry_ids",
        ):
            if k not in fn:
                vr.err(f"{ctx}: missing {k!r}")
        name = fn.get("function_name")
        if isinstance(name, str) and name and f"def {name}" not in snippet and f"def {name}(" not in snippet:
            vr.warn(f"{ctx}: function_name {name!r} not found as def in codebase_snippet.py")
        if fn.get("affected") is True:
            affected_any = True
        rel = fn.get("related_entry_ids")
        if rel is not None and not isinstance(rel, list):
            vr.err(f"{ctx}: related_entry_ids must be an array")
    listed = doc.get("high_risk_stripe_entries")
    if high_risk_ids:
        if not isinstance(listed, list):
            vr.err("codebase_impact.json: high_risk_stripe_entries must be an array when risks exist")
        else:
            listed_set = {str(x) for x in listed}
            if listed_set != high_risk_ids:
                vr.warn(
                    "codebase_impact.json: high_risk_stripe_entries should match "
                    f"classified Stripe critical/high entry_ids. "
                    f"classified={sorted(high_risk_ids)} file={sorted(listed_set)}"
                )
    else:
        if not doc.get("explanation") and not any(
            not f.get("affected") for f in funcs if isinstance(f, dict)
        ):
            vr.warn(
                "codebase_impact.json: no high-risk Stripe entries; consider explicit "
                "'explanation' field when impact is empty"
            )
    return funcs, affected_any


def _validate_migration_bundle(
    vr: ValidationResult,
    root: Path,
    functions: list[dict[str, Any]],
) -> None:
    mg_path = root / "migration_guides.md"
    mv_path = root / "migration_validation.json"
    if not mg_path.is_file():
        vr.err(f"Missing migration_guides.md: {mg_path}")
    if not mv_path.is_file():
        vr.err(f"Missing migration_validation.json: {mv_path}")
        return
    try:
        mv = _read_json(mv_path)
    except (json.JSONDecodeError, OSError) as e:
        vr.err(f"migration_validation.json: invalid: {e}")
        return
    affected_names = [
        str(f["function_name"])
        for f in functions
        if isinstance(f, dict) and f.get("affected") is True and f.get("function_name")
    ]
    mg_text = mg_path.read_text(encoding="utf-8") if mg_path.is_file() else ""
    for name in affected_names:
        if name not in mg_text:
            vr.err(
                f"migration_guides.md: must reference each affected function ({name!r} missing)"
            )
    if not affected_names and len(mg_text.strip()) < 20:
        vr.warn("migration_guides.md: very short while no affected functions - ensure explicit no-op message")

    # Validate after-code snippets in migration_validation.json
    blocks = mv.get("migrations") or mv.get("blocks") or mv.get("results")
    if isinstance(blocks, list):
        for i, b in enumerate(blocks):
            if not isinstance(b, dict):
                continue
            code = b.get("after_code") or b.get("after") or b.get("code")
            if not isinstance(code, str) or not code.strip():
                continue
            try:
                ast.parse(code)
            except SyntaxError as e:
                vr.err(f"migration_validation.json block[{i}]: after_code invalid Python: {e}")
    elif isinstance(mv, dict) and "syntax_valid" in mv:
        if mv.get("syntax_valid") is False:
            vr.err("migration_validation.json: syntax_valid is false - after code must not be marked ready")
    else:
        vr.warn(
            "migration_validation.json: expected 'migrations' / 'blocks' / 'results' list "
            "with after_code for AST checks"
        )


def _validate_impact_report(vr: ValidationResult, root: Path) -> None:
    path = root / "impact_report.md"
    if not path.is_file():
        vr.err(f"Missing impact_report.md: {path}")
        return
    text = path.read_text(encoding="utf-8")
    lowered = _norm_heading(text)
    for section in IMPACT_REPORT_SECTIONS:
        if section not in lowered:
            vr.err(f"impact_report.md: missing required section heading containing {section!r}")


def _validate_llm_calls(vr: ValidationResult, root: Path, source_ids: list[str]) -> None:
    canonical = root / "llm_calls.jsonl"
    legacy = root / "llm_logs" / "stage1_classification.jsonl"
    if not canonical.is_file():
        if legacy.is_file():
            vr.err(
                f"Required llm_calls.jsonl missing ({canonical}). "
                f"Found legacy {legacy} - aggregate pipeline logs into llm_calls.jsonl per spec."
            )
        else:
            vr.err(f"Missing required llm_calls.jsonl: {canonical}")
        return
    try:
        rows = _read_jsonl(canonical)
    except (OSError, ValueError) as e:
        vr.err(f"llm_calls.jsonl: {e}")
        return
    if not rows:
        vr.err("llm_calls.jsonl: must contain at least one JSON object per line")
        return
    for i, rec in enumerate(rows, start=1):
        ctx = f"llm_calls.jsonl line {i}"
        if not isinstance(rec, dict):
            vr.err(f"{ctx}: record must be an object")
            continue
        missing = LLM_LOG_KEYS - rec.keys()
        if missing:
            vr.err(f"{ctx}: missing keys {sorted(missing)}")
        extra = set(rec.keys()) - LLM_LOG_KEYS
        if extra:
            vr.warn(f"{ctx}: unknown extra keys {sorted(extra)}")
        eids = rec.get("entry_ids")
        if eids is not None and not isinstance(eids, list):
            vr.err(f"{ctx}: entry_ids must be an array")
        elif isinstance(eids, list) and not all(isinstance(x, str) for x in eids):
            vr.err(f"{ctx}: entry_ids must be an array of strings")
        ia = rec.get("input_artifacts")
        if not isinstance(ia, list) or not all(isinstance(x, str) for x in ia):
            vr.err(f"{ctx}: input_artifacts must be an array of path strings")
        for k in ("stage", "timestamp", "provider", "prompt_hash", "output_artifact"):
            v = rec.get(k)
            if not isinstance(v, str) or not v:
                vr.err(f"{ctx}: {k} must be a non-empty string")
        ts = rec.get("timestamp")
        if isinstance(ts, str) and not ISO_TS_RE.match(ts) and not ISO_DATE_RE.match(ts):
            vr.warn(f"{ctx}: timestamp may not be ISO-8601: {ts!r}")
        m = rec.get("model")
        if m is not None and not isinstance(m, str):
            vr.err(f"{ctx}: model must be string or null")
        sid = rec.get("source_id")
        if sid is not None and not isinstance(sid, str):
            vr.err(f"{ctx}: source_id must be string or null")

    # One Stage-1 record per configured source (successful or skipped with output artifact)
    stage1_sources: set[str] = set()
    for rec in rows:
        if not isinstance(rec, dict):
            continue
        st = rec.get("stage", "")
        if not isinstance(st, str):
            continue
        if "STAGE1" in st.upper() or st.upper() in ("CLASSIFICATION", "CHANGELOGS_CLASSIFIED"):
            sid = rec.get("source_id")
            if isinstance(sid, str) and sid:
                stage1_sources.add(sid)
    missing_sources = set(source_ids) - stage1_sources
    if missing_sources:
        vr.err(
            "llm_calls.jsonl: must include a Stage 1 classification record per configured "
            f"source_id; missing: {sorted(missing_sources)}"
        )

    stage2 = [r for r in rows if isinstance(r, dict) and "STAGE2" in str(r.get("stage", "")).upper()]
    if not stage2:
        vr.err("llm_calls.jsonl: no Stage 2 (codebase impact) record found (stage should reference STAGE2)")
    else:
        for r in stage2:
            ia = r.get("input_artifacts") or []
            joined = " ".join(ia) if isinstance(ia, list) else ""
            if "codebase_snippet.py" not in joined:
                st = r.get("stage", "?")
                vr.err(
                    f"llm_calls.jsonl: Stage 2 record ({st!r}) must list codebase_snippet.py in input_artifacts"
                )

    stage3 = [r for r in rows if isinstance(r, dict) and "STAGE3" in str(r.get("stage", "")).upper()]
    if not stage3:
        vr.err("llm_calls.jsonl: no Stage 3 (migration) record found")


def _validate_security_alerts(vr: ValidationResult, root: Path, classified_doc: dict[str, Any] | None) -> None:
    if classified_doc is None:
        return
    security_ids: list[tuple[str, str]] = []
    for block in classified_doc.get("sources") or []:
        if not isinstance(block, dict):
            continue
        sid = block.get("source_id")
        for row in block.get("classifications") or []:
            if isinstance(row, dict) and row.get("change_type") == "security":
                eid = row.get("entry_id")
                if isinstance(eid, str) and isinstance(sid, str):
                    security_ids.append((sid, eid))
    path = root / "security_alerts.json"
    if not security_ids:
        if path.is_file():
            vr.warn("security_alerts.json exists but no security classifications - optional file")
        return
    if not path.is_file():
        vr.err(
            f"security_alerts.json required when security classifications exist "
            f"({len(security_ids)}); missing {path}"
        )
        return
    try:
        doc = _read_json(path)
    except (json.JSONDecodeError, OSError) as e:
        vr.err(f"security_alerts.json: invalid: {e}")
        return
    alerts = doc.get("alerts") if isinstance(doc, dict) else None
    if not isinstance(alerts, list):
        vr.err("security_alerts.json: top-level 'alerts' must be an array")
        return
    for i, a in enumerate(alerts):
        ctx = f"security_alerts.json alerts[{i}]"
        if not isinstance(a, dict):
            vr.err(f"{ctx}: must be object")
            continue
        for k in ("entry_id", "source_id", "severity", "summary", "draft_slack_notification"):
            if k not in a:
                vr.err(f"{ctx}: missing {k!r}")
        slack = str(a.get("draft_slack_notification", ""))
        bad = ("sk_live_", "sk_test_", "xoxb-", "-----BEGIN", "PRIVATE KEY-----")
        for token in bad:
            if token.lower() in slack.lower():
                vr.warn(f"{ctx}: draft_slack_notification may contain sensitive token pattern {token!r}")


def _validate_optional_markdown_json(vr: ValidationResult, root: Path) -> None:
    for name in ("version_pinning.md", "delta_processing_report.json", "typescript_migration.md"):
        p = root / name
        if not p.is_file():
            continue
        if name.endswith(".json"):
            try:
                _read_json(p)
            except (json.JSONDecodeError, OSError) as e:
                vr.err(f"{name}: invalid JSON: {e}")
        elif p.stat().st_size < 10:
            vr.warn(f"{name}: file is nearly empty")


def run_validation(root: Path) -> ValidationResult:
    vr = ValidationResult()
    root = root.resolve()

    for rel in REQUIRED_FILES:
        p = root / rel
        if rel == "llm_calls.jsonl":
            continue
        if not p.is_file():
            vr.err(f"Missing required file: {p}")

    parsed_dir = root / PARSED_DIR
    if not parsed_dir.is_dir():
        vr.err(f"Missing required directory: {parsed_dir}")

    source_ids = _validate_changelog_sources(vr, root)
    if not source_ids:
        try:
            sources = load_changelog_sources(root / "changelog_sources.json")
            source_ids = [s.source_id for s in sources]
        except (OSError, ValueError, json.JSONDecodeError):
            pass

    classified_doc: dict[str, Any] | None = None
    filter_ref: date | None = None
    cpath = root / "classified_changes.json"
    if cpath.is_file() and cpath.stat().st_size > 0:
        try:
            classified_doc = _read_json(cpath)
            filter_ref = _parse_ref_date_from_classified(classified_doc)
        except (json.JSONDecodeError, OSError) as e:
            vr.err(f"classified_changes.json: could not read for filter date: {e}")

    if filter_ref is None:
        vr.warn(
            "Could not parse classified_changes.generated_at for 90-day verification; "
            "skipping strict date cutoff check"
        )

    parsed_map = _validate_parsed_changelogs(vr, root, source_ids, filter_ref=filter_ref)
    cd = _validate_classified_changes(vr, root, parsed_map)
    if cd is not None:
        classified_doc = cd

    high_risk = _stripe_high_risk_entry_ids(classified_doc) if classified_doc else set()
    functions, _ = _validate_codebase_impact(vr, root, high_risk)
    _validate_migration_bundle(vr, root, functions)
    _validate_impact_report(vr, root)
    _validate_security_alerts(vr, root, classified_doc)
    _validate_llm_calls(vr, root, source_ids)
    _validate_optional_markdown_json(vr, root)

    return vr


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Validate pipeline artifacts.")
    ap.add_argument(
        "--root",
        type=Path,
        default=ROOT,
        help="Project root (default: directory containing validate.py)",
    )
    ap.add_argument(
        "--create-missing",
        action="store_true",
        help="Create dummy placeholder artifacts for missing required files before validating.",
    )
    args = ap.parse_args(argv)
    root = args.root.resolve()
    if args.create_missing:
        created = _create_missing_dummy_artifacts(root)
        if created:
            print("Created dummy artifacts:")
            for path in created:
                print(f"  {path.relative_to(root).as_posix()}")
        else:
            print("No missing artifacts to create.")

    missing = _print_artifact_presence(root)
    if missing and not args.create_missing:
        print("Tip: run with --create-missing to add dummy placeholders for missing files.")

    vr = run_validation(root)

    for w in vr.warnings:
        print(f"WARNING: {w}", file=sys.stderr)
    for e in vr.errors:
        print(f"ERROR: {e}", file=sys.stderr)

    if vr.ok:
        print("validate: OK")
        return 0
    print(f"validate: FAILED ({len(vr.errors)} error(s), {len(vr.warnings)} warning(s))", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
