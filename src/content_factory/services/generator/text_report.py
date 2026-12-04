"""Pure rendering of the read-only text quality report.

The database door loads rows and builds the report; this module only turns
already loaded rows into text or JSON. It never writes, opens a connection or
reads the runtime directory, so one bad legacy row must not hide the rest of
the week.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from content_factory.schemas.generator.text_report import (
    ReportItem,
    TextReport,
    TextReportRow,
)

_SHORT_HASH = 8
_MISSING = "—"


def build_report(profile: str, rows: Sequence[TextReportRow]) -> TextReport:
    """Build a report from already loaded rows of one profile.

    Args:
        profile: Profile identifier such as ``psychology/profile_9``.
        rows: Rows ordered newest first by the database door.

    Returns:
        Report with the same order as ``rows``.
    """
    return TextReport(profile=profile, items=tuple(_item(row) for row in rows))


def render_text(report: TextReport) -> str:
    """Render the compact human-readable report."""
    if not report.items:
        return f"нет текстов для {report.profile}"
    return "\n\n".join(_render_item(item) for item in report.items)


def render_json(report: TextReport) -> str:
    """Render the report as the documented JSON document."""
    return json.dumps(
        {
            "profile": report.profile,
            "items": [
                {
                    "stock_stem": item.stock_stem,
                    "title": item.title,
                    "score": item.score,
                    "scores": dict(item.scores),
                    "failed": list(item.failed),
                    "writer_model": item.writer_model,
                    "judge_model": item.judge_model,
                    "prompt_sha256": item.prompt_sha256,
                    "rubric_sha256": item.rubric_sha256,
                    "created_at": item.created_at,
                    "blocks": [list(block) for block in item.blocks],
                }
                for item in report.items
            ],
        },
        ensure_ascii=False,
        indent=2,
    )


def _item(row: TextReportRow) -> ReportItem:
    """Build one report item from a joined database row."""
    return ReportItem(
        stock_stem=row.stock_stem,
        title=row.title,
        score=row.score,
        scores=row.scores,
        failed=row.failed,
        writer_model=row.writer_model,
        judge_model=row.judge_model,
        prompt_sha256=row.prompt_sha256,
        rubric_sha256=row.rubric_sha256,
        created_at=row.created_at,
        blocks=_blocks(row.text_json),
    )


def _blocks(text_json: str) -> tuple[tuple[str, ...], ...]:
    """Parse the saved card into blocks; a broken document has none."""
    try:
        payload: Any = json.loads(text_json)
    except (TypeError, ValueError):
        return ()
    if not isinstance(payload, dict):
        return ()
    blocks = payload.get("blocks")
    if not isinstance(blocks, list):
        return ()
    parsed: list[tuple[str, ...]] = []
    for block in blocks:
        lines = block.get("lines") if isinstance(block, dict) else None
        if not isinstance(lines, list) or not all(isinstance(line, str) for line in lines):
            return ()
        parsed.append(tuple(lines))
    return tuple(parsed)


def _render_item(item: ReportItem) -> str:
    """Render one card as a header, a provenance line and indented blocks."""
    lines = [
        f"{item.created_at}  {_score(item.score)}  {_title(item.title)}",
        f"  writer={item.writer_model} judge={_text(item.judge_model)} "
        f"prompt={_short(item.prompt_sha256)} rubric={_short(item.rubric_sha256)} "
        f"failed={', '.join(item.failed) or _MISSING}",
    ]
    for index, block in enumerate(item.blocks, start=1):
        lines.extend(f"  [{index}] {line}" for line in block)
    return "\n".join(lines)


def _score(value: int | None) -> str:
    """Render a score or the missing-value mark."""
    return _MISSING if value is None else str(value)


def _title(value: str | None) -> str:
    """Render a title or the missing-value mark."""
    return value if value else _MISSING


def _text(value: str | None) -> str:
    """Render an optional model name or the missing-value mark."""
    return value if value else _MISSING


def _short(value: str | None) -> str:
    """Render the short form of a hash, or the missing-value mark."""
    return _MISSING if not value else value[:_SHORT_HASH]


__all__ = ["build_report", "render_json", "render_text"]
