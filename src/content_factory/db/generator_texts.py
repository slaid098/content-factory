"""Text provenance of accepted generator cards.

The text step writes one row per accepted card after the canonical
``text/<stem>.json`` and its sidecar. The row repeats the item identity, so a
repeated tick cannot replace the first accepted card; a missing row is a
missing fact, not an error of the text step. Statements go through the shared
connection port so SQLite and PostgreSQL behave the same.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from content_factory.schemas.generator.text import TextProvenance

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection, Row

_COLUMNS = (
    "run_id, profile, file, stock_stem, text_json, writer_model, judge_model, "
    "prompt_sha256, rubric_sha256, verdict_score, verdict_scores, "
    "verdict_reasons, verdict_failed, attempts, created_at"
)

_INSERT = """
INSERT INTO generator_texts (
    run_id, profile, file, stock_stem, text_json, writer_model, judge_model,
    prompt_sha256, rubric_sha256, verdict_score, verdict_scores,
    verdict_reasons, verdict_failed, attempts, created_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (run_id, profile, file) DO NOTHING
"""

_SELECT = """
SELECT {columns} FROM generator_texts
WHERE run_id = ? AND profile = ? AND file = ?
"""


def save_text(connection: Connection, provenance: TextProvenance) -> None:
    """Insert one provenance row unless the item already has one.

    The insert is a no-op on the existing primary key, so a repeated tick
    keeps the first accepted card and its verdict.

    Args:
        connection: Open connection to the operational database.
        provenance: Accepted card and the circumstances of its generation.
    """
    connection.execute(_INSERT, _params(provenance))
    connection.commit()


def load_text(
    connection: Connection,
    run_id: str,
    profile: str,
    file: str,
) -> TextProvenance | None:
    """Read the provenance of one accepted card, or ``None`` when absent.

    Args:
        connection: Open connection to the operational database.
        run_id: Run of the item.
        profile: Profile of the item.
        file: File name of the item inside its run.

    Returns:
        Stored provenance with parsed verdict fields, or ``None``.
    """
    row = connection.execute(
        _SELECT.format(columns=_COLUMNS),
        (run_id, profile, file),
    ).fetchone()
    return None if row is None else _row(row)


def _params(provenance: TextProvenance) -> tuple[object, ...]:
    """Return the insert parameters of one provenance row."""
    judge_enabled = provenance.judge_model is not None
    return (
        provenance.run_id,
        provenance.profile,
        provenance.file,
        provenance.stock_stem,
        provenance.text_json,
        provenance.writer_model,
        provenance.judge_model,
        provenance.prompt_sha256,
        provenance.rubric_sha256,
        provenance.verdict_score,
        _dump(provenance.verdict_scores) if judge_enabled else None,
        _dump(provenance.verdict_reasons) if judge_enabled else None,
        _dump(list(provenance.verdict_failed)) if judge_enabled else None,
        provenance.attempts,
        provenance.created_at,
    )


def _row(row: Row) -> TextProvenance:
    """Build one provenance value from a database row."""
    return TextProvenance(
        run_id=str(row["run_id"]),
        profile=str(row["profile"]),
        file=str(row["file"]),
        stock_stem=str(row["stock_stem"]),
        text_json=str(row["text_json"]),
        writer_model=str(row["writer_model"]),
        judge_model=_optional_str(row["judge_model"]),
        prompt_sha256=str(row["prompt_sha256"]),
        rubric_sha256=_optional_str(row["rubric_sha256"]),
        verdict_score=_optional_int(row["verdict_score"]),
        verdict_scores=_int_map(row["verdict_scores"]),
        verdict_reasons=_str_map(row["verdict_reasons"]),
        verdict_failed=_str_tuple(row["verdict_failed"]),
        attempts=int(row["attempts"]),
        created_at=str(row["created_at"]),
    )


def _dump(value: object) -> str:
    """Encode one verdict field as JSON."""
    return json.dumps(value, ensure_ascii=False)


def _optional_str(value: object) -> str | None:
    """Return a stored string or ``None``."""
    return None if value is None else str(value)


def _optional_int(value: object) -> int | None:
    """Return a stored integer or ``None``."""
    return None if value is None else int(str(value))


def _int_map(raw: object) -> dict[str, int]:
    """Parse a stored JSON object of integer scores; ``NULL`` means empty."""
    payload = _json(raw)
    if not isinstance(payload, dict):
        return {}
    return {str(name): int(value) for name, value in payload.items()}


def _str_map(raw: object) -> dict[str, str]:
    """Parse a stored JSON object of reasons; ``NULL`` means empty."""
    payload = _json(raw)
    if not isinstance(payload, dict):
        return {}
    return {str(name): str(value) for name, value in payload.items()}


def _str_tuple(raw: object) -> tuple[str, ...]:
    """Parse a stored JSON array of failed criteria; ``NULL`` means empty."""
    payload = _json(raw)
    if not isinstance(payload, list):
        return ()
    return tuple(str(value) for value in payload)


def _json(raw: object) -> object:
    """Decode one optional JSON column."""
    if raw is None:
        return None
    return json.loads(str(raw))


__all__ = ["load_text", "save_text"]
