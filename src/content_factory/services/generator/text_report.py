"""Read-only quality report of the newest accepted text cards of a profile.

The report joins the stored text provenance with the published title and the
item status, so a card is shown only after its video reached the stock. It
never writes to the database and tolerates broken legacy JSON fields: one bad
row must not hide the rest of the week.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect_readonly, db_exists
from content_factory.db.generator_texts import TextReportRow, list_report_rows

_SHORT_HASH = 8
_MISSING = "—"


@dataclass(frozen=True, slots=True)
class ReportItem:
    """One reported card ready for text or JSON rendering."""

    stock_stem: str
    title: str | None
    score: int | None
    scores: Mapping[str, int]
    failed: tuple[str, ...]
    writer_model: str
    judge_model: str | None
    prompt_sha256: str
    rubric_sha256: str | None
    created_at: str
    blocks: tuple[tuple[str, ...], ...]


@dataclass(frozen=True, slots=True)
class TextReport:
    """Newest accepted cards of one profile."""

    profile: str
    items: tuple[ReportItem, ...]


def build_report(data_dir: Path, profile: str, limit: int) -> TextReport:
    """Read the newest accepted cards of one profile from the database.

    A missing database or a non-positive limit is an empty report, not an
    error. A database read failure is left to the caller, which turns it into
    an exit code with a message on stderr.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        profile: Profile identifier such as ``psychology/profile_9``.
        limit: Maximum number of rows; the CLI validates it as positive.

    Returns:
        Report with items ordered newest first.
    """
    if limit <= 0:
        return TextReport(profile=profile, items=())
    db_path = data_dir / DB_DIR / DB_FILENAME
    if not db_exists(db_path):
        return TextReport(profile=profile, items=())
    connection = connect_readonly(db_path)
    try:
        rows = list_report_rows(connection, profile, limit)
    finally:
        connection.close()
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


__all__ = [
    "ReportItem",
    "TextReport",
    "build_report",
    "render_json",
    "render_text",
]
