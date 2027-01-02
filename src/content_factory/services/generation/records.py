"""Statuses, row mapping and validation shared by the generation store.

The module keeps the database vocabulary in one place: status values, the
column lists of the ``gen_*`` tables, the small validation helpers every store
function uses and the mappers from selected rows to schema records. It has no
connection code, so the SQL lives in the sibling store modules.
"""

from __future__ import annotations

import secrets
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from content_factory.schemas.generation.order import GenOrder
from content_factory.schemas.generation.server import GenServer
from content_factory.schemas.generation.supplier_state import SupplierState
from content_factory.schemas.generation.video import GenVideo
from content_factory.utils.fields import non_negative_int, positive_int

ORDER_RUNNING = "running"
ORDER_DONE = "done"
ORDER_STOPPED = "stopped"

VIDEO_QUEUED = "queued"
VIDEO_SUBMITTED = "submitted"
VIDEO_DOWNLOADED = "downloaded"
VIDEO_CHECKED_OK = "checked_ok"
VIDEO_REJECTED = "rejected"
VIDEO_FAILED = "failed"

SERVER_RENTING = "renting"
SERVER_ACTIVE = "active"
SERVER_TO_KILL = "to_kill"
SERVER_KILLED = "killed"

SUPPLIER_PAUSED = "paused"
SUPPLIER_ACTIVE = "active"

SOURCE_MANUAL = "manual"
SOURCE_AUTO = "auto"

REJECT_CHECK = "check"
REJECT_CLEF = "clef"

MAX_ATTEMPTS = 3
ORDER_STOP_VIDEO_FAILED = "video_failed"
METRICS_RETENTION_DAYS = 30

_SEED_MIN = 1
_SEED_MAX = 2**48 - 1
_LENGTH_MIN = 108
_LENGTH_MAX = 132

_VIDEO_FIELDS = (
    "key",
    "order_id",
    "supplier_id",
    "variant_id",
    "prompt_key",
    "seed",
    "length_frames",
    "status",
    "attempts",
    "server_id",
    "prompt_id",
    "file_path",
    "raw_id",
    "reject_reason",
    "failure_reason",
    "created_at",
    "submitted_at",
    "generation_started_at",
    "generation_finished_at",
    "downloaded_at",
    "checked_at",
    "size_bytes",
    "download_ms",
)

_SERVER_FIELDS = (
    "id",
    "contract_id",
    "gpu",
    "status",
    "price_per_hour",
    "inet_up_cost",
    "inet_down_cost",
    "ip",
    "port",
    "ssh_key",
    "rented_at",
    "active_at",
    "last_health_at",
    "to_kill_at",
    "killed_at",
    "kill_reason",
    "items_assigned",
    "items_downloaded",
    "bytes",
    "cost_server_usd",
    "cost_inet_usd",
    "inet_gb",
)


def new_video_key() -> str:
    """Return a random 12-hex key id of one video."""
    return secrets.token_hex(6)


def _iso(now: datetime) -> str:
    """Return the ISO timestamp stored in the generation tables."""
    return now.isoformat()


def _text(value: str, field: str) -> str:
    """Return a stripped non-empty string or reject the argument."""
    text = value.strip()
    if not text:
        raise ValueError(f"{field} не может быть пустым")
    return text


def _choice(value: str, allowed: Sequence[str], field: str) -> str:
    """Return a value from a fixed set or reject it."""
    text = _text(value, field)
    if text not in allowed:
        raise ValueError(f"{field}: недопустимое значение {text!r}")
    return text


def _positive_int(value: int, field: str) -> int:
    """Return an integer of at least one or reject it."""
    number = positive_int(value)
    if number is None:
        raise ValueError(f"{field} должен быть целым >= 1")
    return number


def _non_negative_int(value: int, field: str) -> int:
    """Return an integer of at least zero or reject it."""
    number = non_negative_int(value)
    if number is None:
        raise ValueError(f"{field} должен быть целым >= 0")
    return number


def _int_between(value: int, low: int, high: int, field: str) -> int:
    """Return an integer inside an inclusive range or reject it."""
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"{field} должен быть целым от {low} до {high}")
    return value


def _non_negative_float(value: float, field: str) -> float:
    """Return a non-negative number or reject it."""
    if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
        raise ValueError(f"{field} должен быть числом >= 0")
    return float(value)


def _video_columns(alias: str = "") -> str:
    """Return the video column list, optionally qualified by an alias."""
    prefix = f"{alias}." if alias else ""
    return ", ".join(f"{prefix}{name}" for name in _VIDEO_FIELDS)


def _server_columns(alias: str = "") -> str:
    """Return the server column list, optionally qualified by an alias."""
    prefix = f"{alias}." if alias else ""
    return ", ".join(f"{prefix}{name}" for name in _SERVER_FIELDS)


def _opt_text(value: Any) -> str | None:
    """Map an optional text column to ``str | None``."""
    return None if value is None else str(value)


def _opt_int(value: Any) -> int | None:
    """Map an optional integer column to ``int | None``."""
    return None if value is None else int(value)


def _video_from_row(row: Any) -> GenVideo:
    """Build a video record from a selected row."""
    return GenVideo(
        key=str(row[0]),
        order_id=str(row[1]),
        supplier_id=str(row[2]),
        variant_id=str(row[3]),
        prompt_key=str(row[4]),
        seed=int(row[5]),
        length_frames=int(row[6]),
        status=str(row[7]),
        attempts=int(row[8]),
        server_id=_opt_text(row[9]),
        prompt_id=_opt_text(row[10]),
        file_path=_opt_text(row[11]),
        raw_id=_opt_text(row[12]),
        reject_reason=_opt_text(row[13]),
        failure_reason=_opt_text(row[14]),
        created_at=str(row[15]),
        submitted_at=_opt_text(row[16]),
        generation_started_at=_opt_text(row[17]),
        generation_finished_at=_opt_text(row[18]),
        downloaded_at=_opt_text(row[19]),
        checked_at=_opt_text(row[20]),
        size_bytes=_opt_int(row[21]),
        download_ms=_opt_int(row[22]),
    )


def _order_from_row(row: Any) -> GenOrder:
    """Build an order record from a selected row."""
    return GenOrder(
        id=str(row[0]),
        supplier_id=str(row[1]),
        requested=int(row[2]),
        status=str(row[3]),
        source=str(row[4]),
        stop_reason=_opt_text(row[5]),
        created_at=str(row[6]),
        stopped_at=_opt_text(row[7]),
    )


def _server_from_row(row: Any) -> GenServer:
    """Build a server record from a selected row."""
    return GenServer(
        id=str(row[0]),
        contract_id=_opt_text(row[1]),
        gpu=str(row[2]),
        status=str(row[3]),
        price_per_hour=float(row[4]),
        inet_up_cost=float(row[5]),
        inet_down_cost=float(row[6]),
        ip=_opt_text(row[7]),
        port=_opt_int(row[8]),
        ssh_key=_opt_text(row[9]),
        rented_at=str(row[10]),
        active_at=_opt_text(row[11]),
        last_health_at=_opt_text(row[12]),
        to_kill_at=_opt_text(row[13]),
        killed_at=_opt_text(row[14]),
        kill_reason=_opt_text(row[15]),
        items_assigned=int(row[16]),
        items_downloaded=int(row[17]),
        bytes=int(row[18]),
        cost_server_usd=float(row[19]),
        cost_inet_usd=float(row[20]),
        inet_gb=float(row[21]),
    )


def _state_from_row(row: Any) -> SupplierState:
    """Build a supplier state record from a selected row."""
    return SupplierState(
        supplier_id=str(row[0]),
        mode=str(row[1]),
        target=int(row[2]),
        threshold=int(row[3]),
        pause_reason=_opt_text(row[4]),
        last_error=_opt_text(row[5]),
        rent_fail_streak=int(row[6]),
        updated_at=str(row[7]),
    )
