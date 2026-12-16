"""Content ID client: argv contract, strict JSON and retryable failures."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from tests.unit.production import uniq_fake

from content_factory.exceptions.generator import UniqRetryableError
from content_factory.services.production.uniq_content_id import (
    ContentIdVerdict,
    check_content_id,
    validate_verdict,
)


def _files(tmp_path: Path) -> tuple[Path, Path]:
    original = tmp_path / "исходник [1].mp4"
    candidate = tmp_path / "копия с пробелом.mp4"
    original.write_bytes(b"original")
    candidate.write_bytes(b"candidate")
    return original, candidate


def test_content_id_passes_special_paths_as_argv_and_validates_verdict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executable = uniq_fake.install_content_id(tmp_path / "content-id.py")
    original, candidate = _files(tmp_path)
    argv_log = tmp_path / "argv.json"
    monkeypatch.setenv("FAKE_CONTENT_ID_ARGV", str(argv_log))
    monkeypatch.setenv("FAKE_CONTENT_ID_SCENARIO", "checked")
    monkeypatch.setenv("FAKE_CONTENT_ID_SIMILARITY", "0.25")

    verdict = check_content_id(
        str(executable),
        original=original,
        candidate=candidate,
        timeout=5,
    )

    assert verdict == ContentIdVerdict(True, True, 0.25, None)
    assert json.loads(argv_log.read_text(encoding="utf-8")) == [
        "check",
        "--original",
        str(original),
        "--candidate",
        str(candidate),
        "--json",
    ]


def test_content_id_resolves_relative_paths_against_service_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executable = uniq_fake.install_content_id(tmp_path / "content-id.py")
    original, candidate = _files(tmp_path)
    engine_cwd = tmp_path / "engine-cwd"
    engine_cwd.mkdir()
    argv_log = tmp_path / "argv.json"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FAKE_CONTENT_ID_ARGV", str(argv_log))
    monkeypatch.setenv("FAKE_CONTENT_ID_SCENARIO", "checked")
    monkeypatch.setenv("FAKE_CONTENT_ID_REQUIRE_FILES", "1")

    verdict = check_content_id(
        str(executable),
        original=Path(original.name),
        candidate=Path(candidate.name),
        timeout=5,
        cwd=engine_cwd,
    )

    assert verdict.checked is True
    assert json.loads(argv_log.read_text(encoding="utf-8")) == [
        "check",
        "--original",
        str(original.resolve()),
        "--candidate",
        str(candidate.resolve()),
        "--json",
    ]


def test_content_id_stub_returns_not_checked_with_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executable = uniq_fake.install_content_id(tmp_path / "content-id.py")
    original, candidate = _files(tmp_path)
    monkeypatch.setenv("FAKE_CONTENT_ID_SCENARIO", "stub")

    verdict = check_content_id(
        str(executable),
        original=original,
        candidate=candidate,
        timeout=5,
    )

    assert verdict.available is False
    assert verdict.checked is False
    assert verdict.similarity is None
    assert verdict.reason == "content_id_engine_not_connected"


@pytest.mark.parametrize("scenario", ["exit", "bad_json", "invalid_contract"])
def test_content_id_process_and_contract_failures_are_retryable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    executable = uniq_fake.install_content_id(tmp_path / "content-id.py")
    original, candidate = _files(tmp_path)
    monkeypatch.setenv("FAKE_CONTENT_ID_SCENARIO", scenario)

    with pytest.raises(UniqRetryableError):
        check_content_id(
            str(executable),
            original=original,
            candidate=candidate,
            timeout=5,
        )


def test_content_id_missing_binary_is_retryable(tmp_path: Path) -> None:
    original, candidate = _files(tmp_path)

    with pytest.raises(UniqRetryableError, match="недоступен"):
        check_content_id(
            f"content-id-missing-{tmp_path.name}",
            original=original,
            candidate=candidate,
            timeout=5,
        )


def test_content_id_timeout_is_retryable(tmp_path: Path) -> None:
    script = tmp_path / "slow-content-id.py"
    script.write_text(
        "#!/usr/bin/env python3\nimport time\ntime.sleep(10)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    original, candidate = _files(tmp_path)

    with pytest.raises(UniqRetryableError, match="не уложился"):
        check_content_id(
            str(script),
            original=original,
            candidate=candidate,
            timeout=0.1,
        )


def test_content_id_os_error_is_retryable(tmp_path: Path) -> None:
    script = tmp_path / "broken-content-id"
    script.write_bytes(b"not an executable binary")
    script.chmod(0o755)
    original, candidate = _files(tmp_path)

    with pytest.raises(UniqRetryableError):
        check_content_id(
            str(script),
            original=original,
            candidate=candidate,
            timeout=5,
        )


@pytest.mark.parametrize("label", ["original", "candidate"])
def test_content_id_rejects_an_empty_or_nul_path(tmp_path: Path, label: str) -> None:
    executable = uniq_fake.install_content_id(tmp_path / "content-id.py")
    original, candidate = _files(tmp_path)
    bad = Path("bad\x00path.mp4") if label == "original" else Path("   ")
    if label == "original":
        original = bad
    else:
        candidate = bad

    with pytest.raises(UniqRetryableError, match="путь"):
        check_content_id(
            str(executable),
            original=original,
            candidate=candidate,
            timeout=5,
        )


@pytest.mark.parametrize(
    "document",
    [
        None,
        [],
        "text",
        {
            "schema_version": 2,
            "available": False,
            "checked": False,
            "similarity": None,
            "reason": "x",
        },
        {
            "schema_version": True,
            "available": False,
            "checked": False,
            "similarity": None,
            "reason": "x",
        },
        {"schema_version": 1, "available": 0, "checked": False, "similarity": None, "reason": "x"},
        {
            "schema_version": 1,
            "available": True,
            "checked": False,
            "similarity": 0.1,
            "reason": None,
        },
        {
            "schema_version": 1,
            "available": False,
            "checked": True,
            "similarity": 0.1,
            "reason": "x",
        },
        {
            "schema_version": 1,
            "available": True,
            "checked": True,
            "similarity": True,
            "reason": None,
        },
        {
            "schema_version": 1,
            "available": True,
            "checked": True,
            "similarity": -0.01,
            "reason": None,
        },
        {
            "schema_version": 1,
            "available": True,
            "checked": True,
            "similarity": 1.01,
            "reason": None,
        },
        {
            "schema_version": 1,
            "available": True,
            "checked": True,
            "similarity": float("nan"),
            "reason": None,
        },
        {
            "schema_version": 1,
            "available": True,
            "checked": True,
            "similarity": "0.1",
            "reason": None,
        },
        {
            "schema_version": 1,
            "available": True,
            "checked": True,
            "similarity": None,
            "reason": None,
        },
        {"schema_version": 1, "available": True, "checked": True, "similarity": 0.1, "reason": 7},
        {
            "schema_version": 1,
            "available": False,
            "checked": False,
            "similarity": 0.1,
            "reason": "x",
        },
        {
            "schema_version": 1,
            "available": False,
            "checked": False,
            "similarity": None,
            "reason": None,
        },
        {
            "schema_version": 1,
            "available": False,
            "checked": False,
            "similarity": None,
            "reason": "  ",
        },
    ],
)
def test_content_id_contract_rejects_invalid_documents(document: Any) -> None:
    with pytest.raises(UniqRetryableError):
        validate_verdict(document)


def test_content_id_accepts_boundary_similarities() -> None:
    for similarity in (0, 0.0, 1, 1.0):
        verdict = validate_verdict(
            {
                "schema_version": 1,
                "available": True,
                "checked": True,
                "similarity": similarity,
                "reason": None,
            }
        )
        assert verdict.checked is True
        assert verdict.similarity == float(similarity)
