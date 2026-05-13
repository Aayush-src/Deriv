"""
Changelog ingestion helpers: load sources from changelog_sources.json,
fetch remote content, parse Markdown/HTML with regex-based dates, and
keep entries whose entry date falls within the last N days (default 90).
"""

from __future__ import annotations

import hashlib
import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable, Literal

# ISO 8601 calendar dates in text (changelog convention).
ISO_DATE = re.compile(r"\b(?P<y>\d{4})-(?P<m>\d{2})-(?P<d>\d{2})\b")

# Markdown: heading line that includes at least one ISO date (e.g. "## 22.1.1 - 2026-05-06").
MD_DATED_HEADING = re.compile(r"^(?P<hashes>#{1,3})\s+(?P<rest>.+)$")

# HTML5 <time datetime="YYYY-MM-DD">
HTML_TIME_DATETIME = re.compile(
    r"<time\b[^>]*\bdatetime\s*=\s*[\"'](?P<date>\d{4}-\d{2}-\d{2})[\"'][^>]*>",
    re.IGNORECASE | re.DOTALL,
)

# JSON-LD / meta fallbacks often seen on marketing changelog pages.
HTML_DATE_PUBLISHED = re.compile(
    r'["\']date(?:Published|Modified)?["\']\s*:\s*["\'](?P<date>\d{4}-\d{2}-\d{2})["\']',
    re.IGNORECASE,
)

FormatName = Literal["markdown", "html"]

EMPTY_WINDOW_REASON = "no logs found within last 90 days"

# Strip leading Markdown heading markers for display fields.
MD_HEADING_PREFIX = re.compile(r"^#{1,6}\s+")


@dataclass(frozen=True)
class ChangelogSource:
    source_id: str
    name: str
    url: str
    format: FormatName


@dataclass(frozen=True)
class ParsedChangelogEntry:
    """One logical changelog entry after deterministic parse (before LLM)."""

    source_id: str
    format: FormatName
    entry_date: date
    title: str
    body: str


def load_changelog_sources(path: str | Path) -> list[ChangelogSource]:
    raw = Path(path).read_text(encoding="utf-8")
    data = json.loads(raw)
    out: list[ChangelogSource] = []
    for item in data.get("sources", []):
        fmt = item["format"]
        if fmt not in ("markdown", "html"):
            raise ValueError(f"Unsupported format {fmt!r} for source {item.get('source_id')!r}")
        out.append(
            ChangelogSource(
                source_id=item["source_id"],
                name=item["name"],
                url=item["url"],
                format=fmt,  # type: ignore[arg-type]
            )
        )
    return out


def fetch_url(url: str, *, timeout_s: float = 30.0) -> str:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "DerivChangelogParser/1.0 (+https://example.invalid)"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.read().decode(charset, errors="replace")


def _parse_iso_date(m: re.Match[str]) -> date:
    y, mth, d = int(m.group("y")), int(m.group("m")), int(m.group("d"))
    return date(y, mth, d)


def _first_iso_in_string(s: str) -> date | None:
    m = ISO_DATE.search(s)
    return _parse_iso_date(m) if m else None


def _last_iso_in_string(s: str) -> date | None:
    last: date | None = None
    for m in ISO_DATE.finditer(s):
        try:
            last = _parse_iso_date(m)
        except ValueError:
            continue
    return last


def parse_markdown_entries(text: str, *, source_id: str) -> list[ParsedChangelogEntry]:
    """
    Split Markdown on dated headings (lines starting with # that contain YYYY-MM-DD).
    Title is the full heading line; body runs until the next dated heading.
    """
    lines = text.splitlines()
    heading_indices: list[int] = []
    heading_dates: list[date] = []
    heading_titles: list[str] = []

    for i, line in enumerate(lines):
        if not line.startswith("#"):
            continue
        md_m = MD_DATED_HEADING.match(line)
        if not md_m:
            continue
        d = _last_iso_in_string(md_m.group("rest"))
        if d is None:
            continue
        heading_indices.append(i)
        heading_dates.append(d)
        heading_titles.append(line.strip())

    if not heading_indices:
        return []

    entries: list[ParsedChangelogEntry] = []
    for j, start in enumerate(heading_indices):
        end = heading_indices[j + 1] if j + 1 < len(heading_indices) else len(lines)
        body_lines = lines[start + 1 : end]
        body = "\n".join(body_lines).strip()
        entries.append(
            ParsedChangelogEntry(
                source_id=source_id,
                format="markdown",
                entry_date=heading_dates[j],
                title=heading_titles[j],
                body=body,
            )
        )
    return entries


def parse_html_entries(text: str, *, source_id: str) -> list[ParsedChangelogEntry]:
    """
    Deterministic HTML strategy (regex-first):
    1) Each <time datetime="YYYY-MM-DD"> starts an entry; title is that tag's slice (truncated).
    2) Supplement with datePublished-style JSON fields (deduped by (date, nearby slug)).
    Bodies are bounded windows so we never emit the whole page as one entry.
    """
    entries: list[ParsedChangelogEntry] = []
    seen: set[tuple[date, str]] = set()

    # Primary: <time datetime="...">
    for m in HTML_TIME_DATETIME.finditer(text):
        raw_date = m.group("date")
        try:
            d = datetime.strptime(raw_date, "%Y-%m-%d").date()
        except ValueError:
            continue
        start = m.start()
        # Body window: after the <time...> tag closes up to next <time or end.
        tag_end = text.find(">", m.end() - 1)
        if tag_end == -1:
            tag_end = m.end()
        after_tag = tag_end + 1
        next_time = HTML_TIME_DATETIME.search(text, after_tag)
        end = next_time.start() if next_time else len(text)
        chunk = text[after_tag:end].strip()
        title = _html_title_from_window(text, start)
        body = _trim_body_window(chunk, max_chars=8000)
        key = (d, title[:200])
        if key in seen:
            continue
        seen.add(key)
        entries.append(
            ParsedChangelogEntry(
                source_id=source_id,
                format="html",
                entry_date=d,
                title=title,
                body=body,
            )
        )

    # Secondary: embedded JSON-LD dates (many pages repeat the same story without <time>)
    for m in HTML_DATE_PUBLISHED.finditer(text):
        raw_date = m.group("date")
        try:
            d = datetime.strptime(raw_date, "%Y-%m-%d").date()
        except ValueError:
            continue
        start = max(0, m.start() - 400)
        end = min(len(text), m.end() + 4000)
        window = text[start:end]
        title = f"{source_id} — datePublished {raw_date}"
        body = _trim_body_window(window, max_chars=8000)
        key = (d, "jsonld:" + str(m.start()))
        if key in seen:
            continue
        seen.add(key)
        entries.append(
            ParsedChangelogEntry(
                source_id=source_id,
                format="html",
                entry_date=d,
                title=title,
                body=body,
            )
        )

    entries.sort(key=lambda e: (e.entry_date, e.title))
    return entries


def _html_title_from_window(full: str, time_match_start: int) -> str:
    """Best-effort: previous line-like text before <time>."""
    head = full[max(0, time_match_start - 300) : time_match_start]
    # Strip tags for a short title
    stripped = re.sub(r"<[^>]+>", " ", head)
    stripped = re.sub(r"\s+", " ", stripped).strip()
    if not stripped:
        return "HTML changelog entry"
    return stripped[-160:]


def _trim_body_window(s: str, *, max_chars: int) -> str:
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) <= max_chars:
        return s
    return s[: max_chars - 3] + "..."


def _strip_heading_markers(line: str) -> str:
    return MD_HEADING_PREFIX.sub("", line).strip()


def _version_or_date_from_title(title_line: str) -> str:
    """Human-facing version/date label (deterministic, no LLM)."""
    return _strip_heading_markers(title_line)


def _infer_change_type_raw(title: str, body: str) -> str | None:
    """
    Deterministic hint string from vendor wording (not taxonomy classification).
    First matching signal line wins.
    """
    for block in (title, body):
        for raw_line in block.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if "⚠️" in line or "\u26a0\ufe0f" in line:
                return line[:500]
            low = line.lower()
            keys = (
                "breaking change",
                "breaking:",
                "deprecated",
                "deprecation",
                "security fix",
                "security:",
                "cve-",
            )
            if any(k in low for k in keys):
                return line[:500]
    return None


def _entry_id_sequential(*, source_id: str, index: int) -> str:
    """
    Short, LLM-friendly entry id: {source_id}-NNN (1-based, zero-padded to 3).
    Long SHA-256 ids were hallucinated/copied incorrectly by Gemini in Stage 1,
    so we use a stable positional id documented in the task spec example
    (e.g. "stripe_node-001").
    """
    if index < 1:
        raise ValueError("entry index must be >= 1")
    return f"{source_id}-{index:03d}"


def _content_fingerprint(*, published_at: str | None, change_title: str, change_body: str) -> str:
    """Optional content hash retained for traceability; not used as entry_id."""
    h = hashlib.sha256()
    for part in (published_at or "", change_title, change_body):
        h.update(part.encode("utf-8"))
        h.update(b"\0")
    return h.hexdigest()


def parsed_entry_to_record(
    entry: ParsedChangelogEntry,
    *,
    source_name: str,
    index: int,
) -> dict[str, object]:
    """Shape written to parsed_changelogs/{source_id}.json entries[]."""
    published = entry.entry_date.isoformat()
    change_title = _strip_heading_markers(entry.title)
    version_or_date = _version_or_date_from_title(entry.title)
    change_body = entry.body
    change_type_raw = _infer_change_type_raw(change_title, change_body)
    entry_id = _entry_id_sequential(source_id=entry.source_id, index=index)
    fingerprint = _content_fingerprint(
        published_at=published,
        change_title=change_title,
        change_body=change_body,
    )
    return {
        "entry_id": entry_id,
        "source_id": entry.source_id,
        "source": source_name,
        "version_or_date": version_or_date,
        "published_at": published,
        "change_title": change_title,
        "change_body": change_body,
        "change_type_raw": change_type_raw,
        "content_sha256": fingerprint,
    }


def parse_raw_changelog(text: str, *, source: ChangelogSource) -> list[ParsedChangelogEntry]:
    if source.format == "markdown":
        return parse_markdown_entries(text, source_id=source.source_id)
    if source.format == "html":
        return parse_html_entries(text, source_id=source.source_id)
    raise AssertionError("unreachable")


def filter_entries_within_days(
    entries: Iterable[ParsedChangelogEntry],
    *,
    days: int = 90,
    reference: date | None = None,
) -> list[ParsedChangelogEntry]:
    """
    Keep entries with entry_date >= reference - days.
    `reference` defaults to today's date in UTC (stable for CI; override in tests).
    """
    ref = reference or datetime.now(timezone.utc).date()
    cutoff = ref - timedelta(days=days)
    return [e for e in entries if e.entry_date >= cutoff]


def ingest_and_filter_recent(
    sources_path: str | Path,
    *,
    days: int = 90,
    reference: date | None = None,
    fetcher: Callable[[str], str] | None = None,
) -> list[ParsedChangelogEntry]:
    """
    End-to-end: load JSON, fetch each URL, parse, concatenate, apply 90-day filter.
    `fetcher` is injectable for tests (defaults to fetch_url).
    """
    _, grouped = ingest_filter_and_group_by_source(
        sources_path, days=days, reference=reference, fetcher=fetcher
    )
    out: list[ParsedChangelogEntry] = []
    for _src, entries in grouped.items():
        out.extend(entries)
    return out


def ingest_filter_and_group_by_source(
    sources_path: str | Path,
    *,
    days: int = 90,
    reference: date | None = None,
    fetcher: Callable[[str], str] | None = None,
) -> tuple[list[ChangelogSource], dict[str, list[ParsedChangelogEntry]]]:
    """
    Fetch → parse (deterministic) → **90-day filter** → group by source_id.
    Older rows are dropped before any downstream stage (e.g. LLM classification).
    """
    fetch = fetcher or fetch_url
    sources = load_changelog_sources(sources_path)
    ref = reference or datetime.now(timezone.utc).date()
    grouped: dict[str, list[ParsedChangelogEntry]] = {}
    for src in sources:
        try:
            content = fetch(src.url)
        except (urllib.error.URLError, OSError) as exc:
            raise RuntimeError(f"Failed to fetch {src.source_id} ({src.url}): {exc}") from exc
        parsed = parse_raw_changelog(content, source=src)
        recent = filter_entries_within_days(parsed, days=days, reference=ref)
        grouped[src.source_id] = recent
    return sources, grouped


def write_parsed_changelog_artifacts(
    sources: list[ChangelogSource],
    grouped: dict[str, list[ParsedChangelogEntry]],
    *,
    out_dir: str | Path,
) -> None:
    """
    Write parsed_changelogs/{source_id}.json per configured source.
    Empty window → entries: [] and reason explaining no rows in the 90-day window.
    """
    root = Path(out_dir)
    root.mkdir(parents=True, exist_ok=True)
    for src in sources:
        entries = grouped.get(src.source_id, [])
        path = root / f"{src.source_id}.json"
        if not entries:
            payload: dict[str, object] = {
                "source_id": src.source_id,
                "source": src.name,
                "entries": [],
                "reason": EMPTY_WINDOW_REASON,
            }
        else:
            payload = {
                "source_id": src.source_id,
                "source": src.name,
                "entries": [
                    parsed_entry_to_record(e, source_name=src.name, index=i)
                    for i, e in enumerate(entries, start=1)
                ],
            }
        path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def run_ingestion_to_parsed_files(
    sources_path: str | Path,
    *,
    parsed_dir: str | Path | None = None,
    days: int = 90,
    reference: date | None = None,
    fetcher: Callable[[str], str] | None = None,
) -> tuple[list[ChangelogSource], dict[str, list[ParsedChangelogEntry]]]:
    """
    Full ingestion: read changelog_sources.json, fetch, parse, 90-day filter,
    write parsed_changelogs/{source_id}.json (pre-LLM / Stage 1 input).
    """
    sources, grouped = ingest_filter_and_group_by_source(
        sources_path, days=days, reference=reference, fetcher=fetcher
    )
    base = Path(sources_path).resolve().parent
    out = Path(parsed_dir) if parsed_dir is not None else base / "parsed_changelogs"
    write_parsed_changelog_artifacts(sources, grouped, out_dir=out)
    return sources, grouped


if __name__ == "__main__":
    import sys

    root = Path(__file__).resolve().parent
    cfg = root / "changelog_sources.json"
    ref = date.fromisoformat(sys.argv[1]) if len(sys.argv) > 1 else None
    sources, grouped = run_ingestion_to_parsed_files(cfg, days=90, reference=ref)
    total = sum(len(v) for v in grouped.values())
    print(f"wrote parsed_changelogs/ for {len(sources)} source(s); entries_within_90d_total={total}")
    for s in sources:
        n = len(grouped.get(s.source_id, []))
        status = "empty" if n == 0 else f"{n} entries"
        print(f"- {s.source_id}: {status}")
