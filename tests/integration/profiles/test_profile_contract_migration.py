"""Integration tests of the explicit title contract migration.

The fixtures emulate the four active production profiles: two dating profiles
with a fixed title, a psychology profile whose title policy was implicit and a
uniq profile that declared generated titles without using them.
"""

from __future__ import annotations

import importlib.util
import shutil
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.profiles.contracts import CONTRACT_PROFILES
from content_factory.services.profile_contracts import apply_contract_plan, build_contract_plan
from content_factory.services.titles import client as titles_client
from content_factory.services.titles.client import GENERAL_TITLE_RULES

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "migrate_profile_contracts.py"
_PROFILES = CONTRACT_PROFILES
_MODEL = "titles-test-model"
_FIXED_1 = "Первое название"
_FIXED_2 = "Второе название"
_PSYCHOLOGY_TEXT_PROMPT = "- CUSTOM PSYCHOLOGY TITLE RULES\n"

_PSYCHOLOGY_PROMPT = """You write short titles for short vertical videos.
Return exactly 3 different title options as a JSON object:
{"titles": ["...", "...", "..."]}.
Rules:
- Each title must describe something visible in the frames.
- Use 2 to 7 words and 15 to 70 characters.
- Write the titles in Russian (ru).
- Make the options different in kind: one says what happens, one names a mood or
  a detail, one is a short lively phrase.
- Do not start every option with the same word.
- Do not invent places, names, brands or events that are not visible.
- Do not use the words "видео", "video", "ролик", "shorts", "клип" or "clip".
- Do not use hashtags, links, @mentions, emojis or quotation marks.
- Use only letters, digits, spaces and the punctuation .,!?—:-…
- Do not repeat or closely paraphrase these recent titles:
- Старое название
Return JSON only, with no explanation."""


def _load_cli() -> ModuleType:
    """Load ``scripts/migrate_profile_contracts.py`` without a scripts package."""
    spec = importlib.util.spec_from_file_location("migrate_profile_contracts", _SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_yaml(path: Path, data: dict[str, Any]) -> None:
    """Write one YAML file in a plain readable form."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )


def _load_yaml(path: Path) -> dict[str, Any]:
    """Read one profile YAML as plain Python data."""
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _profile_path(root: Path, profile_id: str) -> Path:
    """Return the ``profile.yaml`` of one profile."""
    return root / profile_id / "profile.yaml"


def _title(root: Path, profile_id: str) -> dict[str, Any]:
    """Return the ``delivery.title`` mapping of one profile."""
    delivery = _load_yaml(_profile_path(root, profile_id))["delivery"]
    title = delivery["title"]
    assert isinstance(title, dict)
    return title


def _set_title(root: Path, profile_id: str, title: dict[str, Any]) -> None:
    """Replace ``delivery.title`` of one profile."""
    path = _profile_path(root, profile_id)
    data = _load_yaml(path)
    data.setdefault("delivery", {})["title"] = title
    _write_yaml(path, data)


def _snapshot(root: Path) -> dict[str, bytes]:
    """Return every file of the profiles directory as relative path and bytes."""
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _assets(root: Path) -> dict[str, bytes]:
    """Return every profile file except the YAML files themselves."""
    return {
        name: content
        for name, content in _snapshot(root).items()
        if not name.endswith("profile.yaml")
    }


def _dating_data(value: str, note: str, **extra: Any) -> dict[str, Any]:
    """Return a dating profile with a fixed title."""
    title: dict[str, Any] = {"mode": "fixed", "value": value, **extra}
    return {
        "profile_type": "shorts",
        "method": "generation",
        "pipeline": ["generation", "text", "assembly"],
        "language": "ru",
        "niche": "dating",
        "custom_note": note,
        "delivery": {"title": title, "hashtags": ["dating"]},
    }


def _psychology_data() -> dict[str, Any]:
    """Return a psychology profile without an explicit title mode."""
    return {
        "profile_type": "shorts",
        "method": "programmatic",
        "pipeline": ["generation", "text", "assembly"],
        "language": "ru",
        "niche": "psychology",
        "custom_note": "keep psychology",
        "delivery": {"hashtags": ["psychology", "mental"]},
    }


def _uniq_data() -> dict[str, Any]:
    """Return a uniq profile with a generated title it does not need."""
    return {
        "profile_type": "shorts",
        "method": "uniqueization",
        "pipeline": ["uniq", "qc", "assembly"],
        "language": "ru",
        "engine_profile": "uniq/segment-speed-v1",
        "custom_note": "keep uniq",
        "delivery": {
            "title": {"mode": "generated", "model": "old-model", "rules": "old rules"},
            "hashtags": ["shorts"],
        },
    }


def _fixture(tmp_path: Path) -> Path:
    """Create the four active profiles with their assets."""
    root = tmp_path / "profiles"
    for profile_id, data in (
        ("dating/profile_1", _dating_data(_FIXED_1, "keep dating one")),
        (
            "dating/profile_2",
            _dating_data(
                _FIXED_2,
                "keep dating two",
                model="stale-model",
                rules="stale rules",
            ),
        ),
        ("psychology/profile_9", _psychology_data()),
        ("uniq/shorts_ru", _uniq_data()),
    ):
        _write_yaml(_profile_path(root, profile_id), data)
    (root / "dating/profile_1/text_prompt.txt").write_text("Датинг-промпт", encoding="utf-8")
    (root / "dating/profile_1/font.bin").write_bytes(b"font")
    (root / "psychology/profile_9/text_prompt.txt").write_text(
        _PSYCHOLOGY_TEXT_PROMPT,
        encoding="utf-8",
    )
    (root / "uniq/shorts_ru/unique_asset.txt").write_text("asset", encoding="utf-8")
    return root


@pytest.fixture
def profiles_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Create the four production profiles and set the title model."""
    monkeypatch.setenv("TITLES_MODEL", _MODEL)
    return _fixture(tmp_path)


def _run(
    capsys: pytest.CaptureFixture[str],
    profiles_dir: Path,
    *args: str,
) -> tuple[int, str]:
    """Run the CLI and return its exit code with stdout and stderr."""
    code = _load_cli().main(["--profiles-dir", str(profiles_dir), *args])
    captured = capsys.readouterr()
    return code, captured.out + captured.err


def test_dry_run_prints_the_plan_and_writes_nothing(
    profiles_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    before = _snapshot(profiles_dir)

    code, output = _run(capsys, profiles_dir)

    assert code == 0
    assert "dry-run" in output
    assert "psychology/profile_9: generated — обновить" in output
    assert "uniq/shorts_ru: none — обновить" in output
    assert _snapshot(profiles_dir) == before


def test_apply_writes_explicit_title_contracts(
    profiles_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, output = _run(capsys, profiles_dir, "--apply")

    assert code == 0, output
    assert _title(profiles_dir, "dating/profile_1") == {"mode": "fixed", "value": _FIXED_1}
    assert _title(profiles_dir, "dating/profile_2") == {"mode": "fixed", "value": _FIXED_2}
    psychology = _load_yaml(_profile_path(profiles_dir, "psychology/profile_9"))
    assert psychology["delivery"]["title"] == {
        "mode": "generated",
        "model": _MODEL,
        "rules": GENERAL_TITLE_RULES,
    }
    assert psychology["delivery"]["hashtags"] == ["psychology", "mental"]
    uniq = _load_yaml(_profile_path(profiles_dir, "uniq/shorts_ru"))
    assert uniq["delivery"]["title"] == {"mode": "none"}
    assert uniq["delivery"]["hashtags"] == ["shorts"]


def test_psychology_rules_reproduce_the_previous_system_prompt(
    profiles_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _run(capsys, profiles_dir, "--apply")[0] == 0

    rules = _title(profiles_dir, "psychology/profile_9")["rules"]
    assert rules == GENERAL_TITLE_RULES
    assert rules != _PSYCHOLOGY_TEXT_PROMPT.strip()
    assert titles_client._system_prompt("ru", ["Старое название"], rules) == _PSYCHOLOGY_PROMPT


def test_apply_keeps_yaml_comments(
    profiles_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = _profile_path(profiles_dir, "psychology/profile_9")
    path.write_text(
        "# редакционный комментарий\n" + path.read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    assert _run(capsys, profiles_dir, "--apply")[0] == 0

    assert "# редакционный комментарий" in path.read_text(encoding="utf-8")


def test_repeated_apply_keeps_the_files_unchanged(
    profiles_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _run(capsys, profiles_dir, "--apply")[0] == 0
    after_first = _snapshot(profiles_dir)

    code, output = _run(capsys, profiles_dir, "--apply")

    assert code == 0
    assert "нечего применять" in output
    assert _snapshot(profiles_dir) == after_first


def test_missing_fixed_value_blocks_every_write(
    profiles_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_title(profiles_dir, "dating/profile_2", {"mode": "fixed"})
    before = _snapshot(profiles_dir)

    code, output = _run(capsys, profiles_dir, "--apply")

    assert code == 1
    assert "dating/profile_2" in output
    assert "value" in output
    assert _snapshot(profiles_dir) == before


def test_missing_profile_blocks_every_write(
    profiles_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    shutil.rmtree(profiles_dir / "psychology/profile_9")
    before = _snapshot(profiles_dir)

    code, output = _run(capsys, profiles_dir, "--apply")

    assert code == 1
    assert "psychology/profile_9" in output
    assert _snapshot(profiles_dir) == before


@pytest.mark.parametrize(
    "title",
    [
        {"mode": "fixed", "value": "Психология"},
        {"mode": "none"},
        {"mode": "generated", "model": "custom-model", "rules": "CUSTOM RULE"},
    ],
)
def test_explicit_psychology_policy_is_not_overwritten(
    profiles_dir: Path,
    capsys: pytest.CaptureFixture[str],
    title: dict[str, Any],
) -> None:
    _set_title(profiles_dir, "psychology/profile_9", title)

    code, output = _run(capsys, profiles_dir, "--apply")

    assert code == 0, output
    assert _title(profiles_dir, "psychology/profile_9") == title


def test_uniq_without_delivery_gets_only_none(
    profiles_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = _profile_path(profiles_dir, "uniq/shorts_ru")
    data = _load_yaml(path)
    data.pop("delivery")
    _write_yaml(path, data)

    assert _run(capsys, profiles_dir, "--apply")[0] == 0

    assert _load_yaml(path)["delivery"] == {"title": {"mode": "none"}}


def test_service_plan_and_apply_rewrite_only_the_implicit_profiles(
    profiles_dir: Path,
) -> None:
    plan = build_contract_plan(profiles_dir, model=_MODEL)

    assert plan.errors == []
    assert {action.profile_id: action.status for action in plan.actions} == {
        "dating/profile_1": "unchanged",
        "dating/profile_2": "update",
        "psychology/profile_9": "update",
        "uniq/shorts_ru": "update",
    }
    assert apply_contract_plan(plan) == (
        "dating/profile_2",
        "psychology/profile_9",
        "uniq/shorts_ru",
    )
    assert apply_contract_plan(build_contract_plan(profiles_dir, model=_MODEL)) == ()


def test_service_apply_refuses_a_blocked_plan(profiles_dir: Path) -> None:
    _set_title(profiles_dir, "dating/profile_2", {"mode": "fixed"})
    plan = build_contract_plan(profiles_dir, model=_MODEL)

    assert plan.errors
    with pytest.raises(ProfileError, match="apply запрещён"):
        apply_contract_plan(plan)


def test_identity_niche_pipeline_and_assets_stay_unchanged(
    profiles_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    before = {
        profile_id: _load_yaml(_profile_path(profiles_dir, profile_id)) for profile_id in _PROFILES
    }
    assets = _assets(profiles_dir)

    assert _run(capsys, profiles_dir, "--apply")[0] == 0

    for profile_id in _PROFILES:
        after = _load_yaml(_profile_path(profiles_dir, profile_id))
        expected = {key: value for key, value in before[profile_id].items() if key != "delivery"}
        actual = {key: value for key, value in after.items() if key != "delivery"}
        assert actual == expected
        for key in ("profile_type", "method", "pipeline", "niche", "language"):
            assert after.get(key) == before[profile_id].get(key)
    assert _assets(profiles_dir) == assets
