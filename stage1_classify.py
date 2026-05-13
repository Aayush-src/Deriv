"""
Stage 1: one Gemini classification call per changelog source (never batched across sources).

Reads parsed_changelogs/{source_id}.json, classifies recent entries using taxonomy.py,
validates output strictly, logs each LLM call, writes all results to classified_changes.json.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from parser import load_changelog_sources

from taxonomy import (
    reconcile_classification_entry_ids,
    stage1_json_schema_for_prompt,
    stage1_output_shape_instruction,
    taxonomy_instruction_block,
    validate_classifications_payload,
)

try:
    from google import genai as google_genai
    from google.genai import types as genai_types
except ImportError:  # pragma: no cover
    google_genai = None  # type: ignore[assignment]
    genai_types = None  # type: ignore[assignment]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _sha256_text(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def _load_env_file(path: Path) -> None:
    """
    Minimal .env loader (no extra dependency). Uses os.environ.setdefault so
    existing environment variables win over the file.
    """
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line.removeprefix("export ").strip()
        if "=" not in line:
            continue
        key, _, rest = line.partition("=")
        key = key.strip()
        if not key:
            continue
        val = rest.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        os.environ.setdefault(key, val)


def _extract_json_object(text: str) -> dict[str, Any]:
    text = text.strip()
    if text.startswith("```"):
        # Strip optional ```json fences
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return json.loads(text)


def _gemini_generate_json(
    *,
    model_name: str,
    prompt: str,
    temperature: float = 0.0,
) -> tuple[str, dict[str, Any]]:
    """
    Gemini generateContent via the official google-genai SDK (see Gemini API quickstart).
    Uses GEMINI_API_KEY from the environment (optionally populated from project .env).
    """
    if google_genai is None or genai_types is None:
        raise RuntimeError(
            "google-genai is not installed. Install with: pip install -U google-genai"
        )
    if not os.environ.get("GEMINI_API_KEY"):
        raise RuntimeError(
            "GEMINI_API_KEY is not set. Add it to your environment or to a .env file "
            "beside changelog_sources.json (loaded automatically before the request)."
        )
    # Client reads GEMINI_API_KEY from the environment by default.
    client = google_genai.Client()
    config = genai_types.GenerateContentConfig(
        temperature=temperature,
        response_mime_type="application/json",
    )
    response = client.models.generate_content(
        model=model_name,
        contents=prompt,
        config=config,
    )
    raw = (response.text or "").strip()
    if not raw and response.candidates:
        parts = response.candidates[0].content.parts
        raw = "".join(getattr(p, "text", "") or "" for p in parts).strip()
    if not raw:
        raise RuntimeError("Gemini returned an empty response body.")
    return raw, _extract_json_object(raw)


def _build_stage1_prompt(
    *,
    source_id: str,
    source_name: str,
    entries_minimal: list[dict[str, Any]],
) -> str:
    return (
        "Task: classify each changelog entry for engineering impact using ONLY the controlled taxonomy.\n\n"
        + taxonomy_instruction_block()
        + "\n"
        + stage1_output_shape_instruction()
        + "\nJSON Schema (for reference; output must conform and use only enum values above):\n"
        + stage1_json_schema_for_prompt()
        + "\n\nSOURCE:\n"
        + json.dumps({"source_id": source_id, "source": source_name}, indent=2)
        + "\n\nENTRIES (classify every entry exactly once):\n"
        + json.dumps(entries_minimal, indent=2, ensure_ascii=False)
        + "\n"
    )


def _minimal_entries_for_llm(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for e in entries:
        out.append(
            {
                "entry_id": e["entry_id"],
                "published_at": e.get("published_at"),
                "version_or_date": e.get("version_or_date"),
                "change_title": e.get("change_title"),
                "change_body": e.get("change_body"),
                "change_type_raw": e.get("change_type_raw"),
            }
        )
    return out


def load_parsed_source_file(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def run_stage1_classification(
    *,
    changelog_sources_path: str | Path,
    parsed_dir: str | Path,
    classified_changes_path: str | Path | None = None,
    llm_log_path: str | Path | None = None,
    model_name: str | None = None,
    gemini_caller: Callable[[str], tuple[str, dict[str, Any]]] | None = None,
) -> None:
    """
    One Gemini call per configured source (sequential). Sources with no parsed entries skip the LLM.
    All per-source payloads are merged into a single classified_changes.json (default: project root).
    """
    root = Path(changelog_sources_path).resolve().parent
    _load_env_file(root / ".env")
    parsed_root = Path(parsed_dir)
    aggregate_path = (
        Path(classified_changes_path)
        if classified_changes_path is not None
        else root / "classified_changes.json"
    )
    log_file = (
        Path(llm_log_path)
        if llm_log_path is not None
        else root / "llm_logs" / "stage1_classification.jsonl"
    )
    model = model_name or os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")

    sources = load_changelog_sources(changelog_sources_path)
    aggregate_path.parent.mkdir(parents=True, exist_ok=True)

    def _default_invoke(prompt: str) -> tuple[str, dict[str, Any]]:
        return _gemini_generate_json(model_name=model, prompt=prompt)

    invoke = gemini_caller if gemini_caller is not None else _default_invoke
    source_payloads: list[dict[str, Any]] = []

    for src in sources:
        sid = src.source_id
        parsed_path = parsed_root / f"{sid}.json"
        if not parsed_path.is_file():
            raise FileNotFoundError(
                f"Missing parsed file for source {sid}: {parsed_path}")
        bundle = load_parsed_source_file(parsed_path)
        entries = bundle.get("entries") or []
        if not isinstance(entries, list):
            raise ValueError(f"{parsed_path}: entries must be a list")

        if not entries:
            payload = {
                "source_id": sid,
                "source": src.name,
                "stage": "CHANGELOGS_CLASSIFIED",
                "model": None,
                "classifications": [],
                "skipped_reason": bundle.get("reason") or "no parsed entries to classify",
            }
            source_payloads.append(payload)
            _append_jsonl(
                log_file,
                {
                    "stage": "STAGE1_CLASSIFY",
                    "source_id": sid,
                    "timestamp": _utc_now_iso(),
                    "model": None,
                    "skipped": True,
                    "reason": payload["skipped_reason"],
                },
            )
            continue

        expected_ids = {str(e["entry_id"]) for e in entries if isinstance(
            e, dict) and "entry_id" in e}
        if len(expected_ids) != len(entries):
            raise ValueError(
                f"{parsed_path}: duplicate or missing entry_id in parsed entries")

        minimal = _minimal_entries_for_llm(entries)  # type: ignore[arg-type]
        prompt = _build_stage1_prompt(
            source_id=sid, source_name=src.name, entries_minimal=minimal)
        prompt_hash = _sha256_text(prompt)
        t0 = time.perf_counter()
        raw_text = ""
        data: dict[str, Any] = {}
        try:
            raw_text, data = invoke(prompt)
            rows = data.get("classifications")
            if not isinstance(rows, list):
                raise ValueError("model response missing classifications array")
            data = {
                "classifications": reconcile_classification_entry_ids(
                    rows, expected_ids
                )
            }
            validate_classifications_payload(
                data, expected_entry_ids=expected_ids)
        except Exception as exc:  # noqa: BLE001 — surface as log + re-raise after log
            err = f"{type(exc).__name__}: {exc}"
            _append_jsonl(
                log_file,
                {
                    "stage": "STAGE1_CLASSIFY",
                    "source_id": sid,
                    "timestamp": _utc_now_iso(),
                    "model": model,
                    "skipped": False,
                    "ok": False,
                    "error": err,
                    "duration_ms": int((time.perf_counter() - t0) * 1000),
                    "prompt_sha256": prompt_hash,
                    "prompt_chars": len(prompt),
                    "response_chars": len(raw_text),
                    "entries_count": len(entries),
                },
            )
            raise
        dt_ms = int((time.perf_counter() - t0) * 1000)
        _append_jsonl(
            log_file,
            {
                "stage": "STAGE1_CLASSIFY",
                "source_id": sid,
                "timestamp": _utc_now_iso(),
                "model": model,
                "skipped": False,
                "ok": True,
                "error": None,
                "duration_ms": dt_ms,
                "prompt_sha256": prompt_hash,
                "prompt_chars": len(prompt),
                "response_chars": len(raw_text),
                "entries_count": len(entries),
            },
        )

        payload_out = {
            "source_id": sid,
            "source": src.name,
            "stage": "CHANGELOGS_CLASSIFIED",
            "model": model,
            "classifications": data["classifications"],
        }
        source_payloads.append(payload_out)

    document = {
        "stage": "CHANGELOGS_CLASSIFIED",
        "generated_at": _utc_now_iso(),
        "default_model": model,
        "sources": source_payloads,
    }
    aggregate_path.write_text(
        json.dumps(document, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    base = Path(__file__).resolve().parent
    run_stage1_classification(
        changelog_sources_path=base / "changelog_sources.json",
        parsed_dir=base / "parsed_changelogs",
    )
    print(
        "Stage 1 classification complete. See classified_changes.json and llm_logs/stage1_classification.jsonl"
    )
