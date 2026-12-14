"""Preflight of the external uniq engine contract."""

from __future__ import annotations

from pathlib import Path

from content_factory.services.production.uniq_engine import is_incompatibility, preflight

_FLAGS = "--input --output --profile --copy-index --attempt --result"


def _script(path: Path, body: str) -> Path:
    path.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _good_engine(path: Path, extra: str = "") -> Path:
    return _script(
        path,
        "import sys\n"
        "if sys.argv[1:] == ['render', '--help']:\n"
        f"    print('usage: render {_FLAGS}')\n"
        "    raise SystemExit(0)\n" + extra + "raise SystemExit(1)\n",
    )


def test_missing_executable_is_incompatible(tmp_path: Path) -> None:
    result = preflight(str(tmp_path / "missing-engine"))

    assert result.ok is False
    assert result.reason is not None
    assert "недоступен" in result.reason


def test_old_job_result_cli_is_rejected(tmp_path: Path) -> None:
    engine = _script(
        tmp_path / "old-engine.py",
        "import sys\n"
        "if sys.argv[1:] == ['render', '--help']:\n"
        "    print('usage: render --job JOB --result RESULT')\n"
        "    raise SystemExit(0)\n"
        "raise SystemExit(1)\n",
    )

    result = preflight(str(engine))

    assert result.ok is False
    assert result.reason is not None
    assert "нет флагов" in result.reason
    assert "--input" in result.reason


def test_help_failure_is_incompatible(tmp_path: Path) -> None:
    engine = _script(
        tmp_path / "broken-engine.py",
        "import sys\nraise SystemExit(2)\n",
    )

    result = preflight(str(engine))

    assert result.ok is False
    assert result.reason is not None
    assert "кодом 2" in result.reason


def test_engine_contract_passes_and_unknown_engine_profile_is_rejected(tmp_path: Path) -> None:
    engine = _good_engine(
        tmp_path / "engine.py",
        "if sys.argv[1:] == ['profiles', '--json']:\n"
        '    print(\'{"profiles": [{"id": "uniq/segment-speed-v1", '
        '"recipe_version": "1"}]}\')\n'
        "    raise SystemExit(0)\n",
    )

    assert preflight(str(engine), engine_profiles=["uniq/segment-speed-v1"]).ok is True
    unknown = preflight(str(engine), engine_profiles=["uniq/other-v1"])

    assert unknown.ok is False
    assert unknown.reason is not None
    assert "не знает profile" in unknown.reason
    assert "uniq/other-v1" in unknown.reason


def test_engine_profile_manifest_accepts_a_plain_id_list(tmp_path: Path) -> None:
    engine = _good_engine(
        tmp_path / "engine.py",
        "if sys.argv[1:] == ['profiles', '--json']:\n"
        "    print('[\"uniq/segment-speed-v1\"]')\n"
        "    raise SystemExit(0)\n",
    )

    assert preflight(str(engine), engine_profiles=["uniq/segment-speed-v1"]).ok is True


def test_engine_without_profiles_command_keeps_the_contract(tmp_path: Path) -> None:
    engine = _good_engine(
        tmp_path / "engine.py",
        "if sys.argv[1:] == ['profiles', '--json']:\n    raise SystemExit(1)\n",
    )

    assert preflight(str(engine), engine_profiles=["uniq/segment-speed-v1"]).ok is True


def test_profiles_output_without_ids_is_not_a_rejection(tmp_path: Path) -> None:
    engine = _good_engine(
        tmp_path / "engine.py",
        "if sys.argv[1:] == ['profiles', '--json']:\n    print('[]')\n    raise SystemExit(0)\n",
    )

    result = preflight(str(engine), engine_profiles=["uniq/segment-speed-v1"])

    assert result.ok is False
    assert result.reason is not None
    assert "не знает profile" in result.reason


def test_incompatibility_markers() -> None:
    assert is_incompatibility("unknown effect") is True
    assert is_incompatibility("unknown_profile: uniq/segment-speed-v1") is True
    assert is_incompatibility("временный сбой ffmpeg") is False
