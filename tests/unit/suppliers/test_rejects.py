"""Reject store: paths under rejects/<supplier>/<variant>/<key><ext> and safe moves."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from content_factory.services.suppliers import rejects


def _work_file(tmp_path: Path, name: str = "render.mp4") -> Path:
    """Create a non-empty artifact in the supplier work tree."""
    work = tmp_path / "work" / "suppliers" / "h3_video"
    work.mkdir(parents=True, exist_ok=True)
    source = work / name
    source.write_bytes(b"rejected-bytes")
    return source


def test_store_reject_moves_file_under_item_key(tmp_path: Path) -> None:
    data_dir = tmp_path / "app_data"
    source = _work_file(tmp_path)

    stored = rejects.store_reject(
        data_dir,
        supplier_id="h3_video",
        variant_id="shy",
        item_key="refill-000007",
        source=source,
    )

    assert stored == data_dir / "rejects" / "h3_video" / "shy" / "refill-000007.mp4"
    assert stored is not None
    assert stored.read_bytes() == b"rejected-bytes"
    assert not source.exists()


def test_store_reject_creates_directories_and_falls_back_to_bin(tmp_path: Path) -> None:
    data_dir = tmp_path / "app_data"
    source = _work_file(tmp_path, "render")

    stored = rejects.store_reject(
        data_dir,
        supplier_id="h3_video",
        variant_id="coquette",
        item_key="refill-000008",
        source=source,
    )

    assert stored == data_dir / "rejects" / "h3_video" / "coquette" / "refill-000008.bin"
    assert stored is not None
    assert stored.parent.is_dir()
    assert stored.read_bytes() == b"rejected-bytes"


def test_store_reject_keeps_foreign_file_and_source(tmp_path: Path) -> None:
    data_dir = tmp_path / "app_data"
    foreign = data_dir / "rejects" / "h3_video" / "shy" / "refill-000007.mp4"
    foreign.parent.mkdir(parents=True)
    foreign.write_bytes(b"other-run")
    source = _work_file(tmp_path)

    stored = rejects.store_reject(
        data_dir,
        supplier_id="h3_video",
        variant_id="shy",
        item_key="refill-000007",
        source=source,
    )

    assert stored is None
    assert foreign.read_bytes() == b"other-run"
    assert source.read_bytes() == b"rejected-bytes"


def test_store_reject_logs_failed_move_without_raising(
    tmp_path: Path,
    log_records: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "app_data"
    source = _work_file(tmp_path)

    def _fail_move(*_args: object, **_kwargs: object) -> None:
        raise OSError("диск переполнен")

    monkeypatch.setattr(rejects.shutil, "move", _fail_move)

    stored = rejects.store_reject(
        data_dir,
        supplier_id="h3_video",
        variant_id="home",
        item_key="refill-000009",
        source=source,
    )

    assert stored is None
    assert source.read_bytes() == b"rejected-bytes"
    messages = " ".join(str(record["message"]) for record in log_records)
    assert "Не удалось перенести брак" in messages


def test_store_reject_refuses_missing_source_without_creating_store(
    tmp_path: Path,
    log_records: list[dict[str, Any]],
) -> None:
    data_dir = tmp_path / "app_data"
    missing = tmp_path / "work" / "suppliers" / "h3_video" / "gone.mp4"

    stored = rejects.store_reject(
        data_dir,
        supplier_id="h3_video",
        variant_id="home",
        item_key="refill-000010",
        source=missing,
    )

    assert stored is None
    assert not (data_dir / "rejects").exists()
    messages = " ".join(str(record["message"]) for record in log_records)
    assert "не сохранён" in messages


def test_store_reject_refuses_unsafe_item_key(tmp_path: Path) -> None:
    data_dir = tmp_path / "app_data"
    source = _work_file(tmp_path)

    stored = rejects.store_reject(
        data_dir,
        supplier_id="h3_video",
        variant_id="shy",
        item_key="../escape",
        source=source,
    )

    assert stored is None
    assert source.exists()
    assert not (tmp_path / "app_data" / "escape.mp4").exists()
