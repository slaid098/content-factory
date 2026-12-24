"""Migration of legacy uniqueization profiles to the raw pool and a recipe."""

from __future__ import annotations

import hashlib
import importlib.util
import math
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

from content_factory.constants import DB_DIR, DB_FILENAME, PROFILES_DIR, SOURCES_DIR, SUPPLIERS_DIR
from content_factory.db import raw_pool as raw_pool_db
from content_factory.db.connection import connect
from content_factory.services.cubes import plan_variants, read_variants

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "migrate_profiles_to_suppliers.py"
_PROFILE = "dating/uniq_1"
_SUPPLIER = "sources-dating-uniq-1"
_SLUG = "dating_uniq_1"
_RAW_VARIANT = "main"
_NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
_LEGACY_KEYS = ("production", "generator", "engine_profile", "content_id", "checks", "jade")


def _load_cli() -> ModuleType:
    """Load ``scripts/migrate_profiles_to_suppliers.py`` as a module."""
    spec = importlib.util.spec_from_file_location("migrate_profiles_to_suppliers_uniq", _SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def cli(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Load the migration CLI without a PostgreSQL DSN."""
    monkeypatch.delenv("CONTENT_FACTORY_DATABASE_URL", raising=False)
    return _load_cli()


def _legacy(**overrides: Any) -> dict[str, Any]:
    """Return a complete legacy uniqueization profile."""
    data: dict[str, Any] = {
        "name": "uniq_1",
        "profile_type": "shorts",
        "method": "uniqueization",
        "pipeline": ["uniq", "qc", "assembly"],
        "language": "ru",
        "niche": "dating",
        "engine_profile": "legacy/engine.yaml",
        "content_id": {"max_similarity": 0.5},
        "font": "arialbd.ttf",
    }
    data.update(overrides)
    for key, value in tuple(data.items()):
        if value is None:
            del data[key]
    return data


def _profile_directory(data_dir: Path, profile_id: str = _PROFILE) -> Path:
    """Return the directory of one profile id."""
    category, name = profile_id.split("/", 1)
    return data_dir / PROFILES_DIR / category / name


def _profile_path(data_dir: Path, profile_id: str = _PROFILE) -> Path:
    """Return the ``profile.yaml`` path of one profile id."""
    return _profile_directory(data_dir, profile_id) / "profile.yaml"


def _engine_path(data_dir: Path, profile_id: str = _PROFILE) -> Path:
    """Return the preserved legacy engine profile path."""
    return _profile_directory(data_dir, profile_id) / "uniq_engine.yaml"


def _source_directory(data_dir: Path, language: str = "ru", slug: str = _SLUG) -> Path:
    """Return the legacy sources directory of one profile."""
    return data_dir / SOURCES_DIR / language / slug


def _write_profile(
    data_dir: Path,
    profile_id: str = _PROFILE,
    *,
    data: dict[str, Any] | None = None,
    sources: bool = True,
    source_names: Sequence[str] = ("clip.mp4",),
    source_bytes: bytes = b"legacy-source-bytes",
    language: str = "ru",
    slug: str | None = None,
    text: str | None = None,
) -> Path:
    """Create a legacy uniqueization profile with its sources and assets."""
    directory = _profile_directory(data_dir, profile_id)
    directory.mkdir(parents=True, exist_ok=True)
    payload = _legacy(name=profile_id.split("/", 1)[1]) if data is None else data
    (directory / "profile.yaml").write_text(
        yaml.safe_dump(payload, allow_unicode=True), encoding="utf-8"
    )
    if text is not None:
        (directory / "text_prompt.txt").write_text(text, encoding="utf-8")
    if sources:
        folder = _source_directory(
            data_dir,
            language,
            slug if slug is not None else profile_id.replace("/", "_"),
        )
        folder.mkdir(parents=True, exist_ok=True)
        for name in source_names:
            path = folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(source_bytes + name.encode())
    return directory


def _init_db(data_dir: Path) -> None:
    """Create the operational database with all migrations."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    connection.close()


def _connection(data_dir: Path) -> Any:
    """Open the operational database for assertions."""
    return connect(data_dir / DB_DIR / DB_FILENAME)


def _yaml(path: Path) -> dict[str, Any]:
    """Read a YAML file as a mapping."""
    payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    return payload


def _snapshot(root: Path) -> dict[str, bytes]:
    """Return every durable file of *root* with its bytes."""
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file() and not path.name.endswith(("-shm", "-wal"))
    }


def _raw_id(supplier_id: str, item_key: str) -> str:
    """Return the deterministic raw id of one imported item."""
    return hashlib.sha256(f"{supplier_id}:{_RAW_VARIANT}:{item_key}".encode()).hexdigest()


def _raw_path(data_dir: Path, item_key: str, suffix: str = ".mp4") -> Path:
    """Return the raw pool path of one imported item."""
    return data_dir / "raw" / _SUPPLIER / _RAW_VARIANT / f"{_raw_id(_SUPPLIER, item_key)}{suffix}"


def _raw_items(data_dir: Path) -> list[Any]:
    """Return every raw item row of the data directory."""
    connection = _connection(data_dir)
    try:
        return raw_pool_db.list_raw_items(connection)
    finally:
        connection.close()


def _run(cli: ModuleType, data_dir: Path, **kwargs: Any) -> Any:
    """Run the migration function on one data directory."""
    return cli.migrate_profiles_to_suppliers(data_dir=data_dir, **kwargs)


def _steps(profile_path: Path) -> list[Mapping[str, Any]]:
    """Return the steps of the migrated ``main`` variant."""
    payload = _yaml(profile_path)
    recipe = payload["recipe"]
    assert isinstance(recipe, dict)
    variants = recipe["variants"]
    assert isinstance(variants, dict)
    steps = variants["main"]["steps"]
    assert isinstance(steps, list)
    return steps


def _step(steps: Sequence[Mapping[str, Any]], step_id: str) -> Mapping[str, Any]:
    """Return one recipe step mapping by id."""
    return next(step for step in steps if step["id"] == step_id)


def test_dry_run_plans_and_writes_nothing(cli: ModuleType, tmp_path: Path) -> None:
    """A dry-run imports nothing into the filesystem or the database."""
    _write_profile(tmp_path)
    _init_db(tmp_path)
    before = _snapshot(tmp_path)
    report = _run(cli, tmp_path)
    assert report.errors == ()
    assert report.results[0].status == "planned"
    assert report.results[0].supplier_id == _SUPPLIER
    assert any(action.kind == "raw" for action in report.results[0].actions)
    assert _snapshot(tmp_path) == before
    assert _raw_items(tmp_path) == []
    assert not _raw_path(tmp_path, "clip.mp4").exists()
    assert not _engine_path(tmp_path).exists()


def test_apply_imports_sources_and_preserves_engine_profile(
    cli: ModuleType, tmp_path: Path
) -> None:
    """Apply copies sources, inserts rows and keeps the legacy profile aside."""
    directory = _write_profile(tmp_path)
    legacy_bytes = (directory / "profile.yaml").read_bytes()
    _init_db(tmp_path)

    report = _run(cli, tmp_path, apply=True)

    assert report.errors == ()
    assert report.results[0].status == "applied"
    raw_path = _raw_path(tmp_path, "clip.mp4")
    assert raw_path.read_bytes() == b"legacy-source-bytesclip.mp4"
    rows = _raw_items(tmp_path)
    assert len(rows) == 1
    row = rows[0]
    assert row.raw_id == _raw_id(_SUPPLIER, "clip.mp4")
    assert row.supplier_id == _SUPPLIER
    assert row.variant_id == _RAW_VARIANT
    assert row.content_type == "video"
    assert row.path == raw_path.relative_to(tmp_path).as_posix()
    assert row.meta["language"] == "ru"
    assert row.meta["slug"] == _SLUG
    assert row.meta["path"] == "clip.mp4"
    assert row.meta["name"] == "clip.mp4"
    assert row.meta["sha256"] == hashlib.sha256(b"legacy-source-bytesclip.mp4").hexdigest()

    assert _engine_path(tmp_path).read_bytes() == legacy_bytes
    payload = _yaml(_profile_path(tmp_path))
    assert payload["profile_id"] == _PROFILE
    assert payload["pipeline"] == ["generation", "assembly"]
    assert payload["recipe"]["variants"]["main"]["type"] == "video"
    for key in _LEGACY_KEYS:
        assert key not in payload
    assert not (tmp_path / SUPPLIERS_DIR).exists()
    assert not list(tmp_path.rglob("*.uniq.json"))


def test_recipe_is_valid_and_qc_config_is_thin(cli: ModuleType, tmp_path: Path) -> None:
    """The migrated recipe passes the loader and exposes only thin uniq_qc keys."""
    directory = _write_profile(tmp_path)
    _init_db(tmp_path)
    assert _run(cli, tmp_path, apply=True).errors == ()

    payload = _yaml(directory / "profile.yaml")
    variants = read_variants(payload, directory)
    assert [variant.id for variant in variants] == ["main"]
    plan_variants(variants)
    steps = _steps(directory / "profile.yaml")
    assert [step["cube"] for step in steps] == [
        "claim",
        "uniq",
        "uniq_qc",
        "sidecar",
        "publish",
    ]
    uniq = _step(steps, "uniq")
    assert uniq["config"] == {
        "engine_profile": f"{PROFILES_DIR}/{_PROFILE}/uniq_engine.yaml",
        "max_attempts": 3,
    }
    qc = _step(steps, "uniq_qc")
    assert set(qc["config"]) <= {"content_id", "content_id_bin", "timeout_s"}
    assert qc["config"]["content_id"] == {"max_similarity": 0.5}
    publish = _step(steps, "publish")
    assert publish["config"]["origin"] == "uniqueization"
    assert publish["config"]["type"] == "video"
    assert publish["config"]["niche"] == "dating"
    assert publish["config"]["language"] == "ru"
    assert publish["config"]["profile_id"] == _PROFILE
    assert publish["inputs"]["uniq"] == {"$step": "uniq_qc", "output": "metadata"}
    assert publish["inputs"]["media"] == {"$step": "uniq_qc", "output": "media"}
    assert steps[-1]["cube"] == "publish"


def test_multiple_sources_are_imported(cli: ModuleType, tmp_path: Path) -> None:
    """Every regular video file of the sources directory is imported."""
    _write_profile(tmp_path, source_names=("b.mp4", "a.mov", "nested/c.webm"))
    _init_db(tmp_path)
    assert _run(cli, tmp_path, apply=True).errors == ()
    rows = _raw_items(tmp_path)
    assert {(row.meta["path"], row.path.rsplit(".", 1)[-1]) for row in rows} == {
        ("a.mov", "mov"),
        ("b.mp4", "mp4"),
        ("nested/c.webm", "webm"),
    }
    assert _raw_path(tmp_path, "a.mov", ".mov").is_file()
    assert _raw_path(tmp_path, "b.mp4", ".mp4").is_file()
    assert _raw_path(tmp_path, "nested/c.webm", ".webm").is_file()


def test_missing_sources_directory_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A missing sources directory is an explicit profile error."""
    _write_profile(tmp_path, sources=False)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "каталог источников не найден" in report.results[0].errors[0]
    assert "recipe" not in _yaml(_profile_path(tmp_path))


def test_empty_sources_directory_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A sources directory without video files is an explicit profile error."""
    _write_profile(tmp_path, source_names=("readme.txt",))
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "нет видеофайлов" in report.results[0].errors[0]
    assert "recipe" not in _yaml(_profile_path(tmp_path))


def test_symlinked_source_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A symlinked source file is rejected instead of followed."""
    _write_profile(tmp_path)
    folder = _source_directory(tmp_path)
    (folder / "clip.mp4").unlink()
    outside = tmp_path.parent / "outside.mp4"
    outside.write_bytes(b"outside")
    (folder / "clip.mp4").symlink_to(outside)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "symlink" in report.results[0].errors[0]


def test_symlinked_source_directory_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A symlinked sources directory is rejected before reading it."""
    _write_profile(tmp_path)
    folder = _source_directory(tmp_path)
    real = folder.with_name(f"{_SLUG}_real")
    folder.rename(real)
    folder.symlink_to(real, target_is_directory=True)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "symlink" in report.results[0].errors[0]


def test_existing_raw_file_with_other_content_fails(cli: ModuleType, tmp_path: Path) -> None:
    """An existing raw file with another content is never overwritten."""
    _write_profile(tmp_path)
    _init_db(tmp_path)
    target = _raw_path(tmp_path, "clip.mp4")
    target.parent.mkdir(parents=True)
    target.write_bytes(b"other-raw-content")
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "другим содержимым" in report.results[0].errors[0]
    assert target.read_bytes() == b"other-raw-content"
    assert _raw_items(tmp_path) == []
    assert "recipe" not in _yaml(_profile_path(tmp_path))


def test_existing_raw_row_with_other_meta_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A raw row with the same id but another identity is a conflict."""
    _write_profile(tmp_path)
    _init_db(tmp_path)
    raw_id = _raw_id(_SUPPLIER, "clip.mp4")
    target = _raw_path(tmp_path, "clip.mp4")
    target.parent.mkdir(parents=True)
    target.write_bytes(b"legacy-source-bytesclip.mp4")
    connection = _connection(tmp_path)
    try:
        raw_pool_db.insert_raw_item(
            connection,
            raw_id=raw_id,
            supplier_id=_SUPPLIER,
            variant_id=_RAW_VARIANT,
            content_type="video",
            path=target.relative_to(tmp_path).as_posix(),
            meta={"sha256": "different"},
            now=_NOW,
        )
        connection.commit()
    finally:
        connection.close()
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "уже занят другими данными" in report.results[0].errors[0]
    assert "recipe" not in _yaml(_profile_path(tmp_path))


def test_existing_identical_engine_is_noop(cli: ModuleType, tmp_path: Path) -> None:
    """An identical ``uniq_engine.yaml`` is left untouched."""
    directory = _write_profile(tmp_path)
    legacy_bytes = (directory / "profile.yaml").read_bytes()
    (directory / "uniq_engine.yaml").write_bytes(legacy_bytes)
    _init_db(tmp_path)
    report = _run(cli, tmp_path, apply=True)
    assert report.errors == ()
    assert _engine_path(tmp_path).read_bytes() == legacy_bytes
    engine_actions = [action for action in report.results[0].actions if action.kind == "engine"]
    assert engine_actions[0].change == "unchanged"


def test_existing_different_engine_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A different ``uniq_engine.yaml`` is reported, not overwritten."""
    directory = _write_profile(tmp_path)
    (directory / "uniq_engine.yaml").write_bytes(b"other: engine\n")
    before = (directory / "profile.yaml").read_bytes()
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "другим содержимым" in report.results[0].errors[0]
    assert (directory / "profile.yaml").read_bytes() == before
    assert (directory / "uniq_engine.yaml").read_bytes() == b"other: engine\n"


@pytest.mark.parametrize("key", ["production", "generator"])
def test_production_and_generator_are_rejected(cli: ModuleType, tmp_path: Path, key: str) -> None:
    """A uniqueization profile with generation settings fails explicitly."""
    _write_profile(tmp_path, data=_legacy(**{key: {"producer": "vast"}}))
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert key in report.results[0].errors[0]
    assert "recipe" not in _yaml(_profile_path(tmp_path))


def test_missing_language_fails(cli: ModuleType, tmp_path: Path) -> None:
    """The language is mandatory and selects the sources directory."""
    _write_profile(tmp_path, data=_legacy(language=None))
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "нет language" in report.results[0].errors[0]


def test_missing_sources_for_language_fails(cli: ModuleType, tmp_path: Path) -> None:
    """The sources are looked up under the profile language and slug."""
    _write_profile(tmp_path, language="de")
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "каталог источников не найден" in report.results[0].errors[0]


@pytest.mark.parametrize(
    ("content_id", "message"),
    [
        (None, "content_id обязателен"),
        ([], "content_id обязателен"),
        ({}, "max_similarity обязателен"),
        ({"max_similarity": "0.5"}, "max_similarity обязателен"),
        ({"max_similarity": 1.5}, "max_similarity должен быть в диапазоне"),
        ({"max_similarity": -0.1}, "max_similarity должен быть в диапазоне"),
        ({"max_similarity": math.nan}, "max_similarity должен быть в диапазоне"),
        ({"max_similarity": True}, "max_similarity обязателен"),
        ({"max_similarity": 0.5, "allow_unchecked_content_id": "yes"}, "должен быть bool"),
        ({"max_similarity": 0.5, "ffprobe": True}, "неподдерживаемые"),
        ({"max_similarity": 0.5, "max_copy_similarity": 0.5}, "неподдерживаемые"),
    ],
)
def test_invalid_content_id_fails(
    cli: ModuleType,
    tmp_path: Path,
    content_id: Any,
    message: str,
) -> None:
    """Invalid or unsupported legacy Content ID settings fail without a write."""
    _write_profile(tmp_path, data=_legacy(content_id=content_id))
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert message in report.results[0].errors[0]
    assert "recipe" not in _yaml(_profile_path(tmp_path))


@pytest.mark.parametrize(
    "overrides",
    [
        {"checks": [{"kind": "clef"}]},
        {"jade": True},
        {"max_copy_similarity": 0.5},
    ],
)
def test_unsupported_legacy_qc_fails(
    cli: ModuleType, tmp_path: Path, overrides: dict[str, Any]
) -> None:
    """Legacy QC without an equivalent never reaches the thin uniq_qc config."""
    _write_profile(tmp_path, data=_legacy(**overrides))
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "неподдерживаемые" in report.results[0].errors[0]
    assert "recipe" not in _yaml(_profile_path(tmp_path))


@pytest.mark.parametrize(
    "overrides",
    [
        {"text_color": "#1A2B3C"},
        {"hug_text": True},
        {"card_width": 0.7},
        {"text_bg_alpha": 0},
        {"footer_text": "Подпись"},
        {"format": {"width": 1080, "height": 1920}},
        {"audio": True},
        {"assembly": {"music": "track.mp3"}},
    ],
)
def test_unsupported_media_processing_fails(
    cli: ModuleType, tmp_path: Path, overrides: dict[str, Any]
) -> None:
    """Legacy card style, format and audio would break the copy_sha256 gate."""
    _write_profile(tmp_path, data=_legacy(**overrides))
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "unsupported legacy overlay/assembly" in report.results[0].errors[0]
    assert "recipe" not in _yaml(_profile_path(tmp_path))


def test_looks_asset_requires_overlay_and_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A looks asset implies a rendered overlay, so uniqueization rejects it."""
    directory = _write_profile(tmp_path)
    (directory / "looks.yaml").write_text("looks: []\n", encoding="utf-8")
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "looks.yaml" in report.results[0].errors[0]
    assert "recipe" not in _yaml(directory / "profile.yaml")


def test_text_pipeline_adds_llm_and_sidecar_payload(cli: ModuleType, tmp_path: Path) -> None:
    """A text block keeps its prompt as an asset and feeds the sidecar."""
    directory = _write_profile(
        tmp_path,
        data=_legacy(
            pipeline=["uniq", "qc", "text", "assembly"],
            text_model="profile-text-model",
        ),
        text="Напиши подпись к ролику.",
    )
    (directory / "fonts").mkdir()
    (directory / "fonts" / "arialbd.ttf").write_bytes(b"font-bytes")
    _init_db(tmp_path)
    report = _run(cli, tmp_path, apply=True)
    assert report.errors == ()
    assert (directory / "recipe" / "text_prompt.txt").read_text(encoding="utf-8") == (
        "Напиши подпись к ролику."
    )
    assert _yaml(directory / "profile.yaml")["pipeline"] == [
        "generation",
        "text",
        "assembly",
    ]
    steps = _steps(directory / "profile.yaml")
    assert [step["cube"] for step in steps] == [
        "claim",
        "uniq",
        "uniq_qc",
        "llm",
        "sidecar",
        "publish",
    ]
    sidecar = _step(steps, "sidecar")
    assert sidecar["inputs"]["payload"] == {"$step": "text", "output": "data"}


def test_text_pipeline_without_prompt_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A text block without a usable prompt fails instead of dropping text."""
    _write_profile(
        tmp_path,
        data=_legacy(
            pipeline=["uniq", "qc", "text", "assembly"],
            text_model="profile-text-model",
        ),
    )
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "text_prompt.txt" in report.results[0].errors[0]
    assert "recipe" not in _yaml(_profile_path(tmp_path))


def test_text_pipeline_without_model_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A text block without a model cannot be expressed by the llm cube."""
    _write_profile(
        tmp_path,
        data=_legacy(pipeline=["uniq", "qc", "text", "assembly"]),
        text="Напиши подпись к ролику.",
    )
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "text_model" in report.results[0].errors[0]


def test_no_text_pipeline_uses_plain_sidecar(cli: ModuleType, tmp_path: Path) -> None:
    """Without a text block the sidecar only carries type and language."""
    directory = _write_profile(tmp_path)
    _init_db(tmp_path)
    assert _run(cli, tmp_path, apply=True).errors == ()
    steps = _steps(directory / "profile.yaml")
    sidecar = _step(steps, "sidecar")
    assert sidecar["inputs"] == {"media": {"$step": "uniq_qc", "output": "media"}}
    assert sidecar["config"] == {"fields": {"type": "video", "language": "ru"}}


def test_repeat_apply_is_idempotent(cli: ModuleType, tmp_path: Path) -> None:
    """A repeated apply neither copies files nor adds rows again."""
    _write_profile(tmp_path)
    _init_db(tmp_path)
    assert _run(cli, tmp_path, apply=True).errors == ()
    before = _snapshot(tmp_path)
    second = _run(cli, tmp_path, apply=True)
    assert second.errors == ()
    assert second.results[0].status == "skipped"
    assert _snapshot(tmp_path) == before
    assert len(_raw_items(tmp_path)) == 1


def test_existing_matching_raw_item_is_noop(cli: ModuleType, tmp_path: Path) -> None:
    """A matching raw row and file make the repeated import a no-op."""
    _write_profile(tmp_path)
    legacy_bytes = _profile_path(tmp_path).read_bytes()
    _init_db(tmp_path)
    assert _run(cli, tmp_path, apply=True).errors == ()
    raw_path = _raw_path(tmp_path, "clip.mp4")
    raw_bytes = raw_path.read_bytes()

    _profile_path(tmp_path).write_bytes(legacy_bytes)
    report = _run(cli, tmp_path, apply=True)

    assert report.errors == ()
    assert len(_raw_items(tmp_path)) == 1
    assert raw_path.read_bytes() == raw_bytes
    assert _profile_path(tmp_path).read_bytes() != legacy_bytes


def test_changed_source_after_import_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A source changed after import conflicts with its stored sha256."""
    _write_profile(tmp_path)
    legacy_bytes = _profile_path(tmp_path).read_bytes()
    _init_db(tmp_path)
    assert _run(cli, tmp_path, apply=True).errors == ()
    raw_path = _raw_path(tmp_path, "clip.mp4")
    raw_bytes = raw_path.read_bytes()

    _profile_path(tmp_path).write_bytes(legacy_bytes)
    folder = _source_directory(tmp_path)
    (folder / "clip.mp4").write_bytes(b"changed-source-bytes")
    report = _run(cli, tmp_path, apply=True)

    assert report.exit_code == 1
    assert "уже занят другими данными" in report.results[0].errors[0]
    assert raw_path.read_bytes() == raw_bytes
    assert _profile_path(tmp_path).read_bytes() == legacy_bytes
    assert len(_raw_items(tmp_path)) == 1


def test_write_failure_rolls_back_files_and_db(
    cli: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A failing profile write leaves no raw file and no raw row."""
    directory = _write_profile(tmp_path)
    before = (directory / "profile.yaml").read_bytes()
    _init_db(tmp_path)
    original = cli._atomic_write_bytes
    state = {"failed": False}

    def flaky(path: Path, payload: bytes) -> None:
        if path.name == "profile.yaml" and not state["failed"]:
            state["failed"] = True
            raise OSError("диск переполнен")
        original(path, payload)

    monkeypatch.setattr(cli, "_atomic_write_bytes", flaky)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert (directory / "profile.yaml").read_bytes() == before
    assert not _engine_path(tmp_path).exists()
    assert not _raw_path(tmp_path, "clip.mp4").exists()
    assert _raw_items(tmp_path) == []


def test_db_insert_failure_rolls_back_files(
    cli: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A failing raw insert restores the files written before it."""
    directory = _write_profile(tmp_path)
    before = (directory / "profile.yaml").read_bytes()
    _init_db(tmp_path)

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise OSError("db down")

    monkeypatch.setattr(cli.raw_pool_db, "insert_raw_item", broken)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert (directory / "profile.yaml").read_bytes() == before
    assert not _engine_path(tmp_path).exists()
    assert not _raw_path(tmp_path, "clip.mp4").exists()
    assert _raw_items(tmp_path) == []


def test_failed_profile_does_not_stop_others(cli: ModuleType, tmp_path: Path) -> None:
    """One broken profile leaves the next one migratable."""
    good = "dating/a_good"
    bad = "dating/b_bad"
    _write_profile(tmp_path, profile_id=good)
    _write_profile(tmp_path, profile_id=bad, sources=False)
    _init_db(tmp_path)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    results = {result.profile_id: result for result in report.results}
    assert results[good].errors == ()
    assert results[bad].errors
    assert "recipe" in _yaml(_profile_path(tmp_path, good))
    assert "recipe" not in _yaml(_profile_path(tmp_path, bad))


def test_broken_legacy_yaml_does_not_stop_others(cli: ModuleType, tmp_path: Path) -> None:
    """Invalid legacy YAML is reported per profile."""
    good = "dating/a_good"
    broken = "dating/b_broken"
    _write_profile(tmp_path, profile_id=good)
    directory = _profile_directory(tmp_path, broken)
    directory.mkdir(parents=True)
    (directory / "profile.yaml").write_text("profile_type: [\n", encoding="utf-8")
    _init_db(tmp_path)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    results = {result.profile_id: result for result in report.results}
    assert results[good].errors == ()
    assert results[broken].errors


def test_supplier_id_collision_fails(cli: ModuleType, tmp_path: Path) -> None:
    """Two profile ids producing one deterministic supplier id conflict."""
    first = "dating/uniq-1"
    second = "dating/uniq_1"
    _write_profile(
        tmp_path,
        profile_id=first,
        slug="dating_uniq-1",
        source_names=("one.mp4",),
    )
    _write_profile(
        tmp_path,
        profile_id=second,
        slug="dating_uniq_1",
        source_names=("two.mp4",),
    )
    _init_db(tmp_path)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    results = {result.profile_id: result for result in report.results}
    assert results[first].errors == ()
    assert "уже занят" in results[second].errors[0]
    assert "recipe" not in _yaml(_profile_path(tmp_path, second))


def test_allow_unchecked_is_preserved(cli: ModuleType, tmp_path: Path) -> None:
    """An explicit legacy canary flag reaches the uniq_qc content_id block."""
    directory = _write_profile(
        tmp_path,
        data=_legacy(content_id={"max_similarity": 0.4, "allow_unchecked_content_id": True}),
    )
    _init_db(tmp_path)
    assert _run(cli, tmp_path, apply=True).errors == ()
    steps = _steps(directory / "profile.yaml")
    assert _step(steps, "uniq_qc")["config"]["content_id"] == {
        "max_similarity": 0.4,
        "allow_unchecked_content_id": True,
    }


def test_empty_legacy_qc_values_are_accepted(cli: ModuleType, tmp_path: Path) -> None:
    """Empty checks and disabled jade carry no behaviour and do not block."""
    directory = _write_profile(
        tmp_path,
        data=_legacy(checks=[], jade=False),
    )
    _init_db(tmp_path)
    assert _run(cli, tmp_path, apply=True).errors == ()
    steps = _steps(directory / "profile.yaml")
    assert "checks" not in _step(steps, "uniq_qc")["config"]
    assert "jade" not in _step(steps, "uniq_qc")["config"]
