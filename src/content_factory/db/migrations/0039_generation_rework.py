"""Database-backed state of the generation rework and supplier row cleanup.

Four tables replace the in-memory coordination of the old generator:
``gen_orders`` keeps one supplier run, ``gen_videos`` every planned video of
that run, ``gen_servers`` the rented Vast.ai servers and
``gen_supplier_state`` the pause mode, goal and failure counters of a
supplier. The consumer tables (``raw_items``, ``raw_claims``,
``content_manifest``, ``stock_items``, delivery) are untouched.

Old supplier rows of ``production_items``, ``step_settings`` and
``step_state`` belong to the removed manual session and recipe steps, so the
migration deletes them. Rows of consumer profiles stay. Statements are
portable between SQLite and PostgreSQL and safe to apply twice.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection

VERSION = "0039"

_SUPPLIER_PREFIX = "supplier/%"

_GEN_ORDERS = """
CREATE TABLE IF NOT EXISTS gen_orders (
    id TEXT PRIMARY KEY,
    supplier_id TEXT NOT NULL,
    requested INTEGER NOT NULL CHECK (requested > 0),
    status TEXT NOT NULL,
    source TEXT NOT NULL,
    stop_reason TEXT,
    created_at TEXT NOT NULL,
    stopped_at TEXT
)
"""

_GEN_VIDEOS = """
CREATE TABLE IF NOT EXISTS gen_videos (
    key TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    supplier_id TEXT NOT NULL,
    variant_id TEXT NOT NULL,
    prompt_key TEXT NOT NULL,
    seed BIGINT NOT NULL CHECK (seed BETWEEN 1 AND 281474976710655),
    length_frames INTEGER NOT NULL CHECK (length_frames BETWEEN 108 AND 132),
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    server_id TEXT,
    prompt_id TEXT,
    file_path TEXT,
    raw_id TEXT,
    reject_reason TEXT,
    failure_reason TEXT,
    created_at TEXT NOT NULL,
    submitted_at TEXT,
    generation_started_at TEXT,
    generation_finished_at TEXT,
    downloaded_at TEXT,
    checked_at TEXT,
    size_bytes INTEGER,
    download_ms INTEGER
)
"""

_GEN_SERVERS = """
CREATE TABLE IF NOT EXISTS gen_servers (
    id TEXT PRIMARY KEY,
    contract_id TEXT,
    gpu TEXT NOT NULL,
    status TEXT NOT NULL,
    price_per_hour REAL NOT NULL DEFAULT 0,
    inet_up_cost REAL NOT NULL DEFAULT 0,
    inet_down_cost REAL NOT NULL DEFAULT 0,
    ip TEXT,
    port INTEGER,
    ssh_key TEXT,
    rented_at TEXT NOT NULL,
    active_at TEXT,
    last_health_at TEXT,
    to_kill_at TEXT,
    killed_at TEXT,
    kill_reason TEXT,
    items_assigned INTEGER NOT NULL DEFAULT 0,
    items_downloaded INTEGER NOT NULL DEFAULT 0,
    bytes INTEGER NOT NULL DEFAULT 0,
    cost_server_usd REAL NOT NULL DEFAULT 0,
    cost_inet_usd REAL NOT NULL DEFAULT 0,
    inet_gb REAL NOT NULL DEFAULT 0
)
"""

_GEN_SUPPLIER_STATE = """
CREATE TABLE IF NOT EXISTS gen_supplier_state (
    supplier_id TEXT PRIMARY KEY,
    mode TEXT NOT NULL DEFAULT 'paused',
    target INTEGER NOT NULL DEFAULT 0,
    threshold INTEGER NOT NULL DEFAULT 0,
    pause_reason TEXT,
    last_error TEXT,
    rent_fail_streak INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
)
"""

_ORDERS_SUPPLIER_INDEX = """
CREATE INDEX IF NOT EXISTS idx_gen_orders_supplier
ON gen_orders (supplier_id, status, created_at)
"""

_VIDEOS_QUEUE_INDEX = """
CREATE INDEX IF NOT EXISTS idx_gen_videos_queue
ON gen_videos (status, order_id, created_at, key)
"""

_VIDEOS_SERVER_INDEX = """
CREATE INDEX IF NOT EXISTS idx_gen_videos_server
ON gen_videos (server_id, status)
"""

_VIDEOS_CHECKED_INDEX = """
CREATE INDEX IF NOT EXISTS idx_gen_videos_downloaded
ON gen_videos (status, downloaded_at, key)
"""

_SERVERS_CONTRACT_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_gen_servers_contract
ON gen_servers (contract_id)
WHERE contract_id IS NOT NULL
"""

_CLEAN_PRODUCTION_ITEMS = "DELETE FROM production_items WHERE profile_id LIKE ?"
_CLEAN_STEP_SETTINGS = "DELETE FROM step_settings WHERE profile_id LIKE ?"
_CLEAN_STEP_STATE = "DELETE FROM step_state WHERE profile_id LIKE ?"


def apply(connection: Connection) -> None:
    """Create the generation tables and drop the old supplier rows.

    Args:
        connection: Open connection whose backend is SQLite or PostgreSQL.
    """
    connection.execute(_GEN_ORDERS)
    connection.execute(_GEN_VIDEOS)
    connection.execute(_GEN_SERVERS)
    connection.execute(_GEN_SUPPLIER_STATE)
    connection.execute(_ORDERS_SUPPLIER_INDEX)
    connection.execute(_VIDEOS_QUEUE_INDEX)
    connection.execute(_VIDEOS_SERVER_INDEX)
    connection.execute(_VIDEOS_CHECKED_INDEX)
    connection.execute(_SERVERS_CONTRACT_INDEX)
    _clean_supplier_rows(connection)


def _clean_supplier_rows(connection: Connection) -> None:
    """Delete queue and step rows whose owner is a removed supplier."""
    for table, statement in (
        ("production_items", _CLEAN_PRODUCTION_ITEMS),
        ("step_settings", _CLEAN_STEP_SETTINGS),
        ("step_state", _CLEAN_STEP_STATE),
    ):
        if connection.has_table(table):
            connection.execute(statement, (_SUPPLIER_PREFIX,))


__all__ = ["VERSION", "apply"]
