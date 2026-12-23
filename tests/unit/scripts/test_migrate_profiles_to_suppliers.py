"""Migration of legacy profiles to suppliers and recipe-only profiles."""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

from content_factory.constants import (
    CONFIG_DIR,
    DB_DIR,
    DB_FILENAME,
    PROFILES_DIR,
    SUPPLIERS_DIR,
)
from content_factory.services.cubes import plan_variants, read_variants
from content_factory.services.suppliers.registry import get_supplier

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "migrate_profiles_to_suppliers.py"
_PROFILE = "dating/profile_1"
_SUPPLIER = "sup-dating-profile-1"
_POSTS = "posts"


def _load_cli() -> ModuleType:
    """Load ``scripts/migrate_profiles_to_suppliers.py`` as a module."""
    spec = importlib.util.spec_from_file_location("migrate_profiles_to_suppliers_cli", _SCRIPT)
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


def _legacy_data(**overrides: Any) -> dict[str, Any]:
    """Return a complete legacy photo card profile."""
    data: dict[str, Any] = {
        "name": "profile_1",
        "profile_type": _POSTS,
        "method": "programmatic",
        "pipeline": ["generation", "text", "assembly"],
        "production": [{"producer": "card", "type": "photo", "qa": ["image"]}],
        "width": 1080,
        "height": 1080,
        "language": "ru",
        "niche": "dating",
        "font": "arialbd.ttf",
        "text_model": "profile-titles-model",
        "size": 0.06,
        "block1_y": 0.62,
        "block2_y": 0.78,
        "gap": 0.05,
        "text_color": "#3B2A20",
        "text_bg_color": "#FFF1DC",
        "text_bg_alpha": 215,
        "block2_bg": "#A9552F",
        "block2_text": "#FFF8EF",
        "block2_alpha": 240,
        "delivery": {
            "title": {
                "mode": "generated",
                "model": "titles-model",
                "rules": "- Describe only what is visible.",
            }
        },
    }
    data.update(overrides)
    for key, value in tuple(data.items()):
        if value is None:
            del data[key]
    return data


def _write_profile(
    data_dir: Path,
    profile_id: str = _PROFILE,
    *,
    data: dict[str, Any] | None = None,
    text: str | None = "Сгенерируй подпись карточки.",
    font: str | None = "local",
    looks: dict[str, Any] | None = None,
) -> Path:
    """Create a legacy profile directory with its assets."""
    category, name = profile_id.split("/", 1)
    directory = data_dir / PROFILES_DIR / category / name
    (directory / "fonts").mkdir(parents=True, exist_ok=True)
    payload = _legacy_data() if data is None else data
    (directory / "profile.yaml").write_text(
        yaml.safe_dump(payload, allow_unicode=True), encoding="utf-8"
    )
    if text is not None:
        (directory / "text_prompt.txt").write_text(text, encoding="utf-8")
    if font == "local":
        (directory / "fonts" / "arialbd.ttf").write_bytes(b"font-bytes")
    elif font == "shared":
        shared = data_dir / PROFILES_DIR / "_shared" / "fonts"
        shared.mkdir(parents=True, exist_ok=True)
        (shared / "arialbd.ttf").write_bytes(b"font-bytes")
    if looks is not None:
        (directory / "looks.yaml").write_text(
            yaml.safe_dump(looks, allow_unicode=True), encoding="utf-8"
        )
    return directory


def _write_settings_db(
    data_dir: Path,
    profile_id: str = _PROFILE,
    *,
    target: int = 30,
    refill_at: int = 4,
) -> Path:
    """Create a minimal database with one legacy generation settings row."""
    db_dir = data_dir / DB_DIR
    db_dir.mkdir(parents=True, exist_ok=True)
    path = db_dir / DB_FILENAME
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "CREATE TABLE step_settings (profile_id TEXT NOT NULL, step TEXT NOT NULL, "
            "mode TEXT NOT NULL, target INTEGER NOT NULL, refill_at INTEGER NOT NULL, "
            '"limit" INTEGER NOT NULL, max_errors INTEGER NOT NULL, '
            "max_idle_ticks INTEGER NOT NULL, updated_at TEXT, "
            "PRIMARY KEY (profile_id, step))"
        )
        connection.execute(
            "INSERT INTO step_settings VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (profile_id, "generation", "manual", target, refill_at, 1, 3, 10, "now"),
        )
        connection.commit()
    finally:
        connection.close()
    return path


def _write_config(data_dir: Path, *, target: int, refill_at: int) -> None:
    """Write a runtime ``config.yaml`` with the global generator goal."""
    directory = data_dir / CONFIG_DIR
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "config.yaml").write_text(
        yaml.safe_dump({"generator": {"target": target, "refill_at": refill_at}}),
        encoding="utf-8",
    )


def _yaml(path: Path) -> dict[str, Any]:
    """Read a YAML file as a mapping."""
    payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    return payload


def _snapshot(root: Path) -> dict[str, bytes]:
    """Return every file of *root* with its bytes."""
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _supplier_path(data_dir: Path, supplier_id: str = _SUPPLIER) -> Path:
    """Return the supplier file path of one id."""
    return data_dir / SUPPLIERS_DIR / supplier_id / "supplier.yaml"


def _profile_path(data_dir: Path, profile_id: str = _PROFILE) -> Path:
    """Return the profile file path of one id."""
    category, name = profile_id.split("/", 1)
    return data_dir / PROFILES_DIR / category / name / "profile.yaml"


def _run(cli: ModuleType, data_dir: Path, **kwargs: Any) -> Any:
    """Run the migration function on one data directory."""
    return cli.migrate_profiles_to_suppliers(data_dir=data_dir, **kwargs)


def _recipe(profile_path: Path) -> dict[str, Any]:
    """Read the recipe variants of a migrated profile."""
    payload = _yaml(profile_path)
    recipe = payload["recipe"]
    assert isinstance(recipe, dict)
    variants = recipe["variants"]
    assert isinstance(variants, dict)
    return variants


def test_dry_run_plans_and_writes_nothing(cli: ModuleType, tmp_path: Path) -> None:
    """A dry-run reports the plan and changes neither files nor the database."""
    _write_profile(tmp_path)
    _write_settings_db(tmp_path)
    before = _snapshot(tmp_path)
    report = _run(cli, tmp_path)
    assert report.errors == ()
    assert report.exit_code == 0
    result = report.results[0]
    assert result.status == "planned"
    assert result.supplier_id == _SUPPLIER
    assert {action.kind for action in result.actions} == {"supplier", "profile"}
    assert _snapshot(tmp_path) == before
    assert not (tmp_path / SUPPLIERS_DIR).exists()


def test_apply_writes_supplier_and_recipe_profile(cli: ModuleType, tmp_path: Path) -> None:
    """Apply creates a valid supplier and a recipe-only profile."""
    _write_profile(tmp_path)
    _write_settings_db(tmp_path)
    report = _run(cli, tmp_path, apply=True)
    assert report.errors == ()
    supplier = get_supplier(tmp_path, _SUPPLIER)
    assert supplier.target == 30
    assert supplier.refill_at == 4
    assert list(supplier.variants) == ["main"]
    steps = supplier.variants["main"].steps
    assert [step.cube for step in steps] == ["background", "stash"]
    assert steps[0].config["style"]["top"] == "#FFF1DC"
    assert steps[0].config["width"] == 1080
    assert steps[-1].config == {"supplier_id": _SUPPLIER, "type": "photo"}

    directory = _profile_path(tmp_path).parent
    payload = _yaml(_profile_path(tmp_path))
    variants = read_variants(payload, directory)
    plan_variants(variants)
    assert list(_recipe(_profile_path(tmp_path))) == ["main"]
    steps = _recipe(_profile_path(tmp_path))["main"]["steps"]
    assert [step["cube"] for step in steps] == ["claim", "llm", "overlay", "sidecar", "publish"]
    assert steps[0]["config"] == {"supplier": _SUPPLIER, "variant": "main"}
    assert steps[1]["config"]["model"] == "profile-titles-model"
    assert steps[1]["config"]["prompt"] == "Сгенерируй подпись карточки."
    overlay = steps[2]
    assert overlay["config"]["format"] == {"width": 1080, "height": 1080, "crop": "crop"}
    assert overlay["config"]["style"]["text_bg_color"] == "#FFF1DC"
    assert overlay["config"]["style"]["block2_bg"] == "#A9552F"
    assert overlay["inputs"]["block1"] == {"$step": "text", "output": "text"}
    publish = steps[-1]["config"]
    assert publish == {
        "type": "photo",
        "niche": "dating",
        "language": "ru",
        "profile_id": _PROFILE,
        "origin": "generation",
    }
    assert steps[-1]["inputs"]["sidecar"] == {"$step": "sidecar", "output": "sidecar"}
    for key in ("production", "generator", "engine_profile", "content_id", "checks", "jade"):
        assert key not in payload
    assert payload["profile_type"] == _POSTS
    assert payload["method"] == "programmatic"
    assert payload["theme"] == "dating"
    assert payload["delivery"]["title"]["mode"] == "generated"


def test_apply_copies_shared_font(cli: ModuleType, tmp_path: Path) -> None:
    """A font from shared fonts is copied into the profile assets."""
    _write_profile(tmp_path, font="shared")
    report = _run(cli, tmp_path, apply=True)
    assert report.errors == ()
    copied = _profile_path(tmp_path).parent / "fonts" / "arialbd.ttf"
    assert copied.read_bytes() == b"font-bytes"
    asset_actions = [action for action in report.results[0].actions if action.kind == "asset"]
    assert len(asset_actions) == 1
    assert asset_actions[0].change == "create"
    style = _recipe(_profile_path(tmp_path))["main"]["steps"][2]["config"]["style"]
    assert style["font"] == str(copied)


def test_local_font_is_not_copied(cli: ModuleType, tmp_path: Path) -> None:
    """A font already inside the profile is referenced without a copy."""
    directory = _write_profile(tmp_path)
    report = _run(cli, tmp_path, apply=True)
    assert report.errors == ()
    assert not any(action.kind == "asset" for action in report.results[0].actions)
    style = _recipe(_profile_path(tmp_path))["main"]["steps"][2]["config"]["style"]
    assert style["font"] == str(directory / "fonts" / "arialbd.ttf")


def test_repeat_apply_is_idempotent(cli: ModuleType, tmp_path: Path) -> None:
    """A second apply skips the migrated profile and changes nothing."""
    _write_profile(tmp_path)
    _write_settings_db(tmp_path)
    assert _run(cli, tmp_path, apply=True).errors == ()
    before = _snapshot(tmp_path)
    report = _run(cli, tmp_path, apply=True)
    assert report.errors == ()
    assert report.results[0].status == "skipped"
    assert report.results[0].actions == ()
    assert _snapshot(tmp_path) == before
    dry = _run(cli, tmp_path)
    assert dry.results[0].status == "skipped"
    assert _snapshot(tmp_path) == before


def test_recipe_profile_is_skipped(cli: ModuleType, tmp_path: Path) -> None:
    """An already recipe-only profile is skipped without any write."""
    category, name = _PROFILE.split("/", 1)
    directory = tmp_path / PROFILES_DIR / category / name
    directory.mkdir(parents=True)
    payload = {
        "profile_type": _POSTS,
        "method": "programmatic",
        "pipeline": ["generation", "text", "assembly"],
        "language": "ru",
        "niche": "dating",
        "recipe": {
            "variants": {
                "photo": {
                    "type": "photo",
                    "steps": [
                        {"id": "claim", "cube": "claim", "config": {"supplier": "h3"}},
                        {"id": "publish", "cube": "publish", "config": {"type": "photo"}},
                    ],
                }
            }
        },
    }
    (directory / "profile.yaml").write_text(
        yaml.safe_dump(payload, allow_unicode=True), encoding="utf-8"
    )
    before = _snapshot(tmp_path)
    report = _run(cli, tmp_path, apply=True)
    assert report.errors == ()
    assert report.results[0].status == "skipped"
    assert _snapshot(tmp_path) == before


def test_multiple_looks_create_variants(cli: ModuleType, tmp_path: Path) -> None:
    """Every look becomes its own supplier and profile variant."""
    _write_profile(
        tmp_path,
        looks={
            "looks": [
                {"id": "c01", "age": 25},
                {"id": "c02", "text_bg_color": "#221133"},
            ]
        },
    )
    report = _run(cli, tmp_path, apply=True)
    assert report.errors == ()
    supplier = get_supplier(tmp_path, _SUPPLIER)
    assert list(supplier.variants) == ["c01", "c02"]
    colors = [
        supplier.variants[variant].steps[0].config["style"]["top"] for variant in ("c01", "c02")
    ]
    assert colors == ["#FFF1DC", "#221133"]
    variants = _recipe(_profile_path(tmp_path))
    assert list(variants) == ["c01", "c02"]
    for variant in ("c01", "c02"):
        steps = variants[variant]["steps"]
        assert steps[0]["config"] == {"supplier": _SUPPLIER, "variant": variant}
        assert steps[-1]["cube"] == "publish"
    payload = _yaml(_profile_path(tmp_path))
    plan_variants(read_variants(payload, _profile_path(tmp_path).parent))


def test_photo_sidecar_allows_empty_title(cli: ModuleType, tmp_path: Path) -> None:
    """A photo sidecar carries no mandatory title, so an empty text publishes."""
    _write_profile(tmp_path)
    assert _run(cli, tmp_path, apply=True).errors == ()
    steps = _recipe(_profile_path(tmp_path))["main"]["steps"]
    sidecar = steps[-2]
    assert sidecar["cube"] == "sidecar"
    assert sidecar["config"] == {"fields": {"type": "photo", "language": "ru"}}
    assert "title" not in sidecar["config"]["fields"]
    assert steps[-1]["config"]["type"] == "photo"


def test_production_type_is_inferred_from_card(cli: ModuleType, tmp_path: Path) -> None:
    """A missing production type means photo for the card producer."""
    data = _legacy_data(production=[{"producer": "card", "qa": ["image"]}])
    _write_profile(tmp_path, data=data)
    report = _run(cli, tmp_path, apply=True)
    assert report.errors == ()
    assert get_supplier(tmp_path, _SUPPLIER).variants["main"].type.value == "photo"


def test_goal_priority_args_over_row_and_config(cli: ModuleType, tmp_path: Path) -> None:
    """Arguments win over the settings row, which wins over the config."""
    _write_profile(tmp_path)
    _write_settings_db(tmp_path, target=30, refill_at=4)
    _write_config(tmp_path, target=50, refill_at=9)
    assert _run(cli, tmp_path, apply=True, target=40, refill_at=7).errors == ()
    supplier = get_supplier(tmp_path, _SUPPLIER)
    assert (supplier.target, supplier.refill_at) == (40, 7)


def test_goal_from_row_without_args(cli: ModuleType, tmp_path: Path) -> None:
    """The step settings row overrides the config file."""
    _write_profile(tmp_path)
    _write_settings_db(tmp_path, target=30, refill_at=4)
    _write_config(tmp_path, target=50, refill_at=9)
    assert _run(cli, tmp_path, apply=True).errors == ()
    supplier = get_supplier(tmp_path, _SUPPLIER)
    assert (supplier.target, supplier.refill_at) == (30, 4)


def test_goal_from_config_without_row(cli: ModuleType, tmp_path: Path) -> None:
    """Without a settings row the config goal is used."""
    _write_profile(tmp_path)
    _write_config(tmp_path, target=50, refill_at=9)
    assert _run(cli, tmp_path, apply=True).errors == ()
    supplier = get_supplier(tmp_path, _SUPPLIER)
    assert (supplier.target, supplier.refill_at) == (50, 9)


def test_goal_defaults_without_config_and_row(cli: ModuleType, tmp_path: Path) -> None:
    """Without config and database the documented 20/2 defaults apply."""
    _write_profile(tmp_path)
    assert _run(cli, tmp_path, apply=True).errors == ()
    supplier = get_supplier(tmp_path, _SUPPLIER)
    assert (supplier.target, supplier.refill_at) == (20, 2)


@pytest.mark.parametrize(
    ("target", "refill_at"),
    [(0, 0), (10, 10), (10, 11), (-1, 0), (5, -1)],
)
def test_invalid_goal_from_args_fails(
    cli: ModuleType, tmp_path: Path, target: int, refill_at: int
) -> None:
    """Invalid argument goals fail the profile before any write."""
    _write_profile(tmp_path)
    before = _snapshot(tmp_path)
    report = _run(cli, tmp_path, apply=True, target=target, refill_at=refill_at)
    assert report.exit_code == 1
    assert report.results[0].errors
    assert _snapshot(tmp_path) == before


def test_invalid_goal_from_row_fails(cli: ModuleType, tmp_path: Path) -> None:
    """An invalid settings row fails the profile without writing."""
    _write_profile(tmp_path)
    _write_settings_db(tmp_path, target=5, refill_at=9)
    before = _snapshot(tmp_path)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert _snapshot(tmp_path) == before
    assert not _supplier_path(tmp_path).exists()


def test_invalid_goal_from_config_fails(cli: ModuleType, tmp_path: Path) -> None:
    """An invalid config goal fails the profile without writing."""
    _write_profile(tmp_path)
    _write_config(tmp_path, target=10, refill_at=10)
    before = _snapshot(tmp_path)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert _snapshot(tmp_path) == before


def test_missing_production_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A programmatic profile without production is rejected."""
    data = _legacy_data(production=None)
    _write_profile(tmp_path, data=data)
    before = _snapshot(tmp_path)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "production" in report.results[0].errors[0]
    assert _snapshot(tmp_path) == before


def test_producer_type_mismatch_fails(cli: ModuleType, tmp_path: Path) -> None:
    """The card producer cannot declare a video type."""
    data = _legacy_data(production=[{"producer": "card", "type": "video", "qa": ["image"]}])
    _write_profile(tmp_path, data=data)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "card" in report.results[0].errors[0]
    assert not _supplier_path(tmp_path).exists()


def test_unknown_producer_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A script producer is not the photo card method."""
    data = _legacy_data(production=[{"producer": "script", "type": "photo", "qa": ["image"]}])
    _write_profile(tmp_path, data=data)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "producer" in report.results[0].errors[0]


def test_unknown_qa_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A QA list that the recipe cannot express is rejected."""
    data = _legacy_data(production=[{"producer": "card", "type": "photo", "qa": ["mp4"]}])
    _write_profile(tmp_path, data=data)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "QA" in report.results[0].errors[0]


def test_missing_text_prompt_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A text pipeline without its prompt file is rejected."""
    _write_profile(tmp_path, text=None)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "text_prompt.txt" in report.results[0].errors[0]
    assert not _supplier_path(tmp_path).exists()


def test_missing_text_model_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A text pipeline without a writer model is rejected."""
    _write_profile(tmp_path, data=_legacy_data(text_model=None))
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "text_model" in report.results[0].errors[0]


def test_missing_font_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A text pipeline without its font asset is rejected."""
    _write_profile(tmp_path, font=None)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "шрифт" in report.results[0].errors[0]


def test_unexpressible_style_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A colour outside the overlay card contract fails the profile."""
    _write_profile(tmp_path, data=_legacy_data(text_color="red"))
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "#RRGGBB" in report.results[0].errors[0]
    assert not _supplier_path(tmp_path).exists()


def test_hug_text_and_card_width_conflict(cli: ModuleType, tmp_path: Path) -> None:
    """The legacy card cannot combine hug_text with card_width."""
    _write_profile(tmp_path, data=_legacy_data(hug_text=True, card_width=0.5))
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "взаимоисключающие" in report.results[0].errors[0]


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("niche", None),
        ("language", None),
        ("profile_id", "../escape"),
        ("width", 0),
        ("height", "1080"),
    ],
)
def test_missing_or_unsafe_identity_fails(
    cli: ModuleType, tmp_path: Path, key: str, value: Any
) -> None:
    """A missing or unsafe publish identity fails the profile."""
    _write_profile(tmp_path, data=_legacy_data(**{key: value}))
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert report.results[0].errors
    assert not _supplier_path(tmp_path).exists()


def test_existing_identical_supplier_is_noop(cli: ModuleType, tmp_path: Path) -> None:
    """An existing supplier with identical content is not rewritten."""
    _write_profile(tmp_path)
    assert _run(cli, tmp_path, apply=True).errors == ()
    supplier_bytes = _supplier_path(tmp_path).read_bytes()
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    _write_profile(fresh)
    _supplier_path(fresh).parent.mkdir(parents=True)
    _supplier_path(fresh).write_bytes(supplier_bytes)
    report = _run(cli, fresh, apply=True)
    assert report.errors == ()
    changes = {action.kind: action.change for action in report.results[0].actions}
    assert changes["supplier"] == "unchanged"
    assert _supplier_path(fresh).read_bytes() == supplier_bytes


def test_existing_different_supplier_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A supplier file with other content is never overwritten."""
    _write_profile(tmp_path)
    _supplier_path(tmp_path).parent.mkdir(parents=True)
    _supplier_path(tmp_path).write_text("target: 1\nrefill_at: 0\nrecipe:\n  variants: {}\n")
    before = _supplier_path(tmp_path).read_bytes()
    profile_before = _profile_path(tmp_path).read_bytes()
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "не перезаписывается" in report.results[0].errors[0]
    assert _supplier_path(tmp_path).read_bytes() == before
    assert _profile_path(tmp_path).read_bytes() == profile_before


def test_existing_asset_directory_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A font copy target that is not a regular file fails the profile."""
    _write_profile(tmp_path, font="shared")
    (tmp_path / PROFILES_DIR / "dating" / "profile_1" / "fonts" / "arialbd.ttf").mkdir()
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "обычным файлом" in report.results[0].errors[0]
    assert not _supplier_path(tmp_path).exists()


def test_supplier_id_is_deterministic_and_safe(cli: ModuleType, tmp_path: Path) -> None:
    """Unsafe characters become a stable safe id and long ids get a hash."""
    assert cli._supplier_id("Dating/Pro File", cli.ProductionMethod.PROGRAMMATIC) == (
        "sup-dating-pro-file"
    )
    long_id = f"dating/{'x' * 120}"
    first = cli._supplier_id(long_id, cli.ProductionMethod.PROGRAMMATIC)
    second = cli._supplier_id(long_id, cli.ProductionMethod.PROGRAMMATIC)
    assert first == second
    assert len(first) <= 64
    assert first.startswith("sup-dating-")
    assert cli._supplier_id("uniq/shorts", cli.ProductionMethod.UNIQUEIZATION).startswith(
        "sources-"
    )


def test_two_profiles_with_one_supplier_id_conflict(cli: ModuleType, tmp_path: Path) -> None:
    """Two profiles that slug to one supplier id: the second fails."""
    first = "dating/profile-1"
    second = "dating/profile_1"
    _write_profile(tmp_path, profile_id=first)
    _write_profile(tmp_path, profile_id=second)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    results = {result.profile_id: result for result in report.results}
    assert results[first].errors == ()
    assert results[second].errors
    assert "supplier_id" in results[second].errors[0]
    assert _supplier_path(tmp_path, "sup-dating-profile-1").is_file()
    assert _yaml(_profile_path(tmp_path, first))["recipe"]
    assert "recipe" not in _yaml(_profile_path(tmp_path, second))


def test_unknown_profile_filter_is_reported(cli: ModuleType, tmp_path: Path) -> None:
    """An unknown --profile id is an error while the rest is processed."""
    _write_profile(tmp_path)
    report = _run(cli, tmp_path, apply=True, profile_ids=[_PROFILE, "missing/profile"])
    assert report.exit_code == 1
    results = {result.profile_id: result for result in report.results}
    assert results[_PROFILE].errors == ()
    assert results["missing/profile"].errors
    assert _supplier_path(tmp_path).is_file()


def test_profile_filter_selects_one_profile(cli: ModuleType, tmp_path: Path) -> None:
    """Only the selected profile is migrated."""
    _write_profile(tmp_path, profile_id=_PROFILE)
    _write_profile(tmp_path, profile_id="dating/profile_2", data=_legacy_data(name="profile_2"))
    report = _run(cli, tmp_path, apply=True, profile_ids=[_PROFILE])
    assert report.errors == ()
    assert [result.profile_id for result in report.results] == [_PROFILE]
    assert _supplier_path(tmp_path).is_file()
    assert not _supplier_path(tmp_path, "sup-dating-profile-2").exists()


def test_profiles_dir_outside_data_dir_is_rejected(cli: ModuleType, tmp_path: Path) -> None:
    """--profiles-dir outside --data-dir is a CLI error."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    with pytest.raises(cli.MigrationError):
        cli.migrate_profiles_to_suppliers(data_dir=data_dir, profiles_dir=outside)
    code = cli.main(["--data-dir", str(data_dir), "--profiles-dir", str(outside)])
    assert code == 2
    assert not (data_dir / SUPPLIERS_DIR).exists()


def test_profiles_dir_only_derives_data_dir(cli: ModuleType, tmp_path: Path) -> None:
    """A lone --profiles-dir uses its parent as data_dir."""
    profiles_dir = tmp_path / PROFILES_DIR
    _write_profile(tmp_path)
    report = cli.migrate_profiles_to_suppliers(profiles_dir=profiles_dir, apply=True)
    assert report.errors == ()
    assert _supplier_path(tmp_path).is_file()


def test_broken_yaml_does_not_stop_other_profiles(cli: ModuleType, tmp_path: Path) -> None:
    """A broken profile is reported while the rest is migrated."""
    good = "dating/a_good"
    bad = "dating/b_bad"
    _write_profile(tmp_path, profile_id=good, data=_legacy_data(name="a_good"))
    broken = tmp_path / PROFILES_DIR / "dating" / "b_bad"
    broken.mkdir(parents=True)
    (broken / "profile.yaml").write_text("profile_type: [unclosed", encoding="utf-8")
    broken_before = (broken / "profile.yaml").read_bytes()
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    results = {result.profile_id: result for result in report.results}
    assert results[good].errors == ()
    assert results[bad].errors
    assert (broken / "profile.yaml").read_bytes() == broken_before
    assert _supplier_path(tmp_path, "sup-dating-a-good").is_file()


def test_dry_run_with_errors_writes_nothing(cli: ModuleType, tmp_path: Path) -> None:
    """A failing profile in a dry-run leaves files and database untouched."""
    _write_profile(tmp_path, profile_id="dating/a_good", data=_legacy_data(name="a_good"))
    _write_profile(tmp_path, profile_id="dating/b_bad", data=_legacy_data(production=None))
    _write_settings_db(tmp_path)
    before = _snapshot(tmp_path)
    report = _run(cli, tmp_path)
    assert report.exit_code == 1
    assert report.results[0].status == "planned"
    assert report.results[1].errors
    assert _snapshot(tmp_path) == before


def test_write_failure_rolls_back_and_continues(
    cli: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A failed profile write restores its files and does not stop the next one."""
    first = "dating/a_first"
    second = "dating/b_second"
    _write_profile(tmp_path, profile_id=first, data=_legacy_data(name="a_first"))
    _write_profile(tmp_path, profile_id=second, data=_legacy_data(name="b_second"))
    first_before = _profile_path(tmp_path, first).read_bytes()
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
    results = {result.profile_id: result for result in report.results}
    assert results[first].errors
    assert results[second].errors == ()
    assert _profile_path(tmp_path, first).read_bytes() == first_before
    assert not _supplier_path(tmp_path, "sup-dating-a-first").exists()
    assert _supplier_path(tmp_path, "sup-dating-b-second").is_file()


def test_partial_manual_edit_is_not_overwritten(cli: ModuleType, tmp_path: Path) -> None:
    """A hand-edited migrated profile is reported instead of rewritten."""
    _write_profile(tmp_path)
    assert _run(cli, tmp_path, apply=True).errors == ()
    payload = _yaml(_profile_path(tmp_path))
    payload["production"] = [{"producer": "card", "type": "photo", "qa": ["image"]}]
    _profile_path(tmp_path).write_text(
        yaml.safe_dump(payload, allow_unicode=True), encoding="utf-8"
    )
    edited = _profile_path(tmp_path).read_bytes()
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "ручная правка" in report.results[0].errors[0]
    assert _profile_path(tmp_path).read_bytes() == edited


def test_symlink_profile_yaml_is_rejected(cli: ModuleType, tmp_path: Path) -> None:
    """A symlinked profile.yaml is an explicit error, not a silent skip."""
    real = tmp_path / "real_profile.yaml"
    real.write_text(yaml.safe_dump(_legacy_data()), encoding="utf-8")
    directory = tmp_path / PROFILES_DIR / "dating" / "profile_1"
    directory.mkdir(parents=True)
    (directory / "profile.yaml").symlink_to(real)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert report.results[0].profile_id == _PROFILE
    assert "symlink" in report.results[0].errors[0]
    assert not _supplier_path(tmp_path).exists()


def test_symlink_shared_font_is_rejected(cli: ModuleType, tmp_path: Path) -> None:
    """A symlinked shared font is an explicit error."""
    _write_profile(tmp_path, font=None)
    shared = tmp_path / PROFILES_DIR / "_shared" / "fonts"
    shared.mkdir(parents=True)
    real = tmp_path / "real.ttf"
    real.write_bytes(b"font-bytes")
    (shared / "arialbd.ttf").symlink_to(real)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "symlink" in report.results[0].errors[0]
    assert not _supplier_path(tmp_path).exists()


def test_font_path_escape_is_rejected(cli: ModuleType, tmp_path: Path) -> None:
    """A font name with a path segment cannot escape the profile."""
    _write_profile(tmp_path, data=_legacy_data(font="../evil.ttf"))
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "шрифта" in report.results[0].errors[0]


def test_cli_exit_codes(cli: ModuleType, tmp_path: Path) -> None:
    """The CLI returns 0 on success and 1 when a profile fails."""
    _write_profile(tmp_path)
    assert cli.main(["--data-dir", str(tmp_path)]) == 0
    assert cli.main(["--data-dir", str(tmp_path), "--apply"]) == 0
    broken = tmp_path / PROFILES_DIR / "dating" / "broken"
    broken.mkdir(parents=True)
    (broken / "profile.yaml").write_text("profile_type: posts\n", encoding="utf-8")
    assert cli.main(["--data-dir", str(tmp_path)]) == 1


def test_cli_requires_at_least_one_directory(cli: ModuleType) -> None:
    """Both paths missing is a usage error."""
    assert cli.main([]) == 2


def test_goal_args_are_validated_for_unsupported_methods(cli: ModuleType, tmp_path: Path) -> None:
    """Invalid --target/--refill-at fail before the method slice decision."""
    category, name = "uniq", "shorts_ru"
    directory = tmp_path / PROFILES_DIR / category / name
    directory.mkdir(parents=True)
    payload = {
        "profile_type": "shorts",
        "method": "uniqueization",
        "pipeline": ["uniq", "qc", "assembly"],
        "language": "ru",
        "niche": "uniq",
        "engine_profile": "uniq/segment-speed-v1",
    }
    (directory / "profile.yaml").write_text(
        yaml.safe_dump(payload, allow_unicode=True), encoding="utf-8"
    )
    before = _snapshot(tmp_path)
    report = _run(cli, tmp_path, apply=True, target=5, refill_at=5)
    assert report.exit_code == 1
    assert "--refill-at" in report.results[0].errors[0]
    assert _snapshot(tmp_path) == before
