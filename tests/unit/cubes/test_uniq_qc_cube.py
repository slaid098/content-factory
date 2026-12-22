"""Behaviour of the local ``uniq_qc`` cube against a stub Content ID executable."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from content_factory.exceptions.cubes import CubePermanentError
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcome,
    CubeOutcomeStatus,
    WorkType,
)
from content_factory.services.cubes import UniqQcCube

_OWNER = "dating/profile_1"
_VARIANT = "variant-1"
_THRESHOLD = 0.3
_SOURCE = b"source-video-bytes"
_MEDIA = b"rendered-copy-bytes"

_STUB = r"""#!@@PYTHON@@
from __future__ import annotations

import json
import os
import sys
import time

args = sys.argv[1:]
scenario = os.environ.get("CONTENT_ID_SCENARIO", "checked")
log = os.environ.get("CONTENT_ID_ARGS_LOG")
if log:
    with open(log, "w", encoding="utf-8") as stream:
        json.dump({"argv": sys.argv, "cwd": os.getcwd()}, stream)
if not args or args[0] != "check":
    raise SystemExit(2)
options = {}
index = 1
while index < len(args):
    token = args[index]
    if token.startswith("--") and index + 1 < len(args) and not args[index + 1].startswith("--"):
        options[token] = args[index + 1]
        index += 2
    else:
        options[token] = None
        index += 1
missing = options.get("--original") is None or options.get("--candidate") is None
if missing or "--json" not in options:
    raise SystemExit(2)
if scenario == "timeout":
    time.sleep(2)
if scenario == "nonzero":
    sys.stderr.write("content-id exploded")
    raise SystemExit(5)
if scenario == "bad_json":
    sys.stdout.write("{broken")
    raise SystemExit(0)
similarity = float(os.environ.get("CONTENT_ID_SIMILARITY", "0.2"))
payloads = {
    "checked": {
        "schema_version": 1,
        "available": True,
        "checked": True,
        "similarity": similarity,
        "reason": "ok",
    },
    "unavailable": {
        "schema_version": 1,
        "available": False,
        "checked": False,
        "similarity": None,
        "reason": "engine not connected",
    },
    "schema_string": {
        "schema_version": "1",
        "available": True,
        "checked": True,
        "similarity": similarity,
        "reason": None,
    },
    "flags_mismatch": {
        "schema_version": 1,
        "available": False,
        "checked": True,
        "similarity": similarity,
        "reason": "x",
    },
    "similarity_high": {
        "schema_version": 1,
        "available": True,
        "checked": True,
        "similarity": 1.5,
        "reason": None,
    },
    "similarity_missing": {
        "schema_version": 1,
        "available": True,
        "checked": True,
        "similarity": None,
        "reason": None,
    },
    "nan_similarity": {
        "schema_version": 1,
        "available": True,
        "checked": True,
        "similarity": float("nan"),
        "reason": None,
    },
    "unchecked_similarity": {
        "schema_version": 1,
        "available": False,
        "checked": False,
        "similarity": 0.1,
        "reason": "x",
    },
    "unchecked_no_reason": {
        "schema_version": 1,
        "available": False,
        "checked": False,
        "similarity": None,
        "reason": "  ",
    },
    "reason_number": {
        "schema_version": 1,
        "available": True,
        "checked": True,
        "similarity": similarity,
        "reason": 5,
    },
    "not_object": [],
}
payload = payloads.get(scenario, payloads["checked"])
sys.stdout.write(json.dumps(payload, allow_nan=True))
"""


@pytest.fixture
def content_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Install the stub Content ID executable and its argv log."""
    path = tmp_path / "fake-content-id"
    path.write_text(_STUB.replace("@@PYTHON@@", sys.executable), encoding="utf-8")
    path.chmod(0o755)
    monkeypatch.setenv("CONTENT_ID_ARGS_LOG", str(tmp_path / "argv.json"))
    monkeypatch.setenv("CONTENT_ID_SCENARIO", "checked")
    monkeypatch.delenv("GENERATOR_CONTENT_ID_EXECUTABLE", raising=False)
    return path


def _sha(data: bytes) -> str:
    """Return the lowercase SHA-256 of a byte string."""
    return hashlib.sha256(data).hexdigest()


def _context(tmp_path: Path) -> CubeContext:
    """Build an isolated data/work context with the profile identity."""
    data_dir = tmp_path / "data"
    work_dir = tmp_path / "work"
    data_dir.mkdir(exist_ok=True)
    work_dir.mkdir(exist_ok=True)
    return CubeContext(
        data_dir=data_dir,
        work_dir=work_dir,
        owner_id=_OWNER,
        variant_id=_VARIANT,
        step_id="uniq_qc",
        content_type="video",
    )


def _result() -> dict[str, Any]:
    """Build a completed engine result that matches the stub artifacts."""
    return {
        "schema_version": 1,
        "status": "completed",
        "engine_version": "engine-1",
        "recipe_version": "recipe-1",
        "output_sha256": _sha(_MEDIA),
        "seed": 41,
        "effects": [{"name": "grain", "opacity": 0.1}],
        "params": {"crf": 20},
        "timings_ms": {"render": 3},
        "qc": {"passed": True, "checks": {"frames": 5}},
    }


def _metadata() -> dict[str, Any]:
    """Build the provenance mapping that the uniq cube hands over."""
    return {
        "source": "source.mp4",
        "copy_id": "copy-1",
        "copy_index": 1,
        "source_sha256": _sha(_SOURCE),
        "copy_sha256": _sha(_MEDIA),
        "engine_profile": "data/uniq-engine.yaml",
        "engine_version": "engine-1",
        "recipe_version": "recipe-1",
        "seed": 41,
        "effects": [{"name": "grain", "opacity": 0.1}],
        "params": {"crf": 20},
        "qc": {"passed": True, "checks": {"frames": 5}},
        "status": "completed",
    }


def _inputs(
    context: CubeContext,
    *,
    metadata: dict[str, Any] | None = None,
    result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Write the stub artifacts and return the four cube inputs."""
    (context.work_dir / "source.mp4").write_bytes(_SOURCE)
    (context.work_dir / "output.mp4").write_bytes(_MEDIA)
    payload = _result() if result is None else result
    (context.work_dir / "result.json").write_text(json.dumps(payload), encoding="utf-8")
    return {
        "media": "output.mp4",
        "source": "source.mp4",
        "result": "result.json",
        "metadata": _metadata() if metadata is None else metadata,
    }


def _config(binary: Path, **extra: Any) -> dict[str, Any]:
    """Build a minimal valid cube config with optional overrides."""
    return {
        "content_id": {"max_similarity": _THRESHOLD},
        "content_id_bin": str(binary),
        **extra,
    }


def _item(inputs: dict[str, Any]) -> list[CubeItem]:
    """Wrap inputs into a one-item batch."""
    return [CubeItem(key="item-1", inputs=inputs)]


def _run(context: CubeContext, config: dict[str, Any], inputs: dict[str, Any]) -> CubeOutcome:
    """Run one item through the cube and return its outcome."""
    result = UniqQcCube().run(_item(inputs), config, context=context)
    assert len(result.outcomes) == 1
    return result.outcomes[0]


def _permanent(
    context: CubeContext,
    config: dict[str, Any],
    inputs: dict[str, Any] | None = None,
) -> None:
    """Assert that the whole batch fails permanently."""
    batch = inputs if inputs is not None else _inputs(context)
    with pytest.raises(CubePermanentError):
        UniqQcCube().run(_item(batch), config, context=context)


def _argv(tmp_path: Path) -> dict[str, Any]:
    """Read the argv log written by the stub Content ID."""
    raw = json.loads((tmp_path / "argv.json").read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    return raw


def test_passport_is_local() -> None:
    """The uniq_qc cube declares local work."""
    cube = UniqQcCube()
    assert cube.passport.name == "uniq_qc"
    assert cube.passport.work_type is WorkType.LOCAL


def test_success_returns_outputs_and_metadata(
    tmp_path: Path,
    content_id: Path,
) -> None:
    """A checked candidate below the threshold yields provenance outputs."""
    context = _context(tmp_path)
    outcome = _run(context, _config(content_id), _inputs(context))

    assert outcome.status is CubeOutcomeStatus.OK
    media = (context.work_dir / "output.mp4").resolve()
    source = (context.work_dir / "source.mp4").resolve()
    assert outcome.outputs["media"] == str(media)
    assert outcome.outputs["source"] == str(source)
    expected_content_id = {
        "available": True,
        "checked": True,
        "similarity": 0.2,
        "reason": "ok",
        "max_similarity": _THRESHOLD,
    }
    metadata = outcome.outputs["metadata"]
    assert metadata["copy_id"] == "copy-1"
    assert metadata["copy_index"] == 1
    assert metadata["engine_profile"] == "data/uniq-engine.yaml"
    assert metadata["seed"] == 41
    assert metadata["qc_passed"] is True
    assert metadata["status"] == "completed"
    assert metadata["content_id"] == expected_content_id
    assert metadata["qc"] == {
        "engine": _metadata()["qc"],
        "hashes": True,
        "content_id": expected_content_id,
    }

    argv = _argv(tmp_path)
    assert argv["argv"][1:] == [
        "check",
        "--original",
        str(source),
        "--candidate",
        str(media),
        "--json",
    ]


def test_content_id_bin_from_environment(
    tmp_path: Path,
    content_id: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without config the executable comes from GENERATOR_CONTENT_ID_EXECUTABLE."""
    monkeypatch.setenv("GENERATOR_CONTENT_ID_EXECUTABLE", str(content_id))
    context = _context(tmp_path)
    config = {"content_id": {"max_similarity": _THRESHOLD}}
    outcome = _run(context, config, _inputs(context))
    assert outcome.status is CubeOutcomeStatus.OK


def test_similarity_equal_to_threshold_passes(
    tmp_path: Path,
    content_id: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The threshold is inclusive: similarity == max_similarity is accepted."""
    monkeypatch.setenv("CONTENT_ID_SIMILARITY", str(_THRESHOLD))
    context = _context(tmp_path)
    outcome = _run(context, _config(content_id), _inputs(context))
    assert outcome.status is CubeOutcomeStatus.OK
    assert outcome.outputs["metadata"]["content_id"]["similarity"] == _THRESHOLD


def test_similarity_above_threshold_is_rejected(
    tmp_path: Path,
    content_id: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A similarity strictly above the threshold rejects the candidate."""
    monkeypatch.setenv("CONTENT_ID_SIMILARITY", "0.31")
    context = _context(tmp_path)
    outcome = _run(context, _config(content_id), _inputs(context))
    assert outcome.status is CubeOutcomeStatus.REJECTED
    assert "similarity" in (outcome.reason or "")
    assert outcome.outputs == {}


def test_unchecked_content_id_rejected_by_default(
    tmp_path: Path,
    content_id: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unchecked response fails closed when the override is absent."""
    monkeypatch.setenv("CONTENT_ID_SCENARIO", "unavailable")
    context = _context(tmp_path)
    outcome = _run(context, _config(content_id), _inputs(context))
    assert outcome.status is CubeOutcomeStatus.REJECTED
    assert "engine not connected" in (outcome.reason or "")


def test_unchecked_content_id_allowed_by_flag(
    tmp_path: Path,
    content_id: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit flag accepts an unchecked response with its reason."""
    monkeypatch.setenv("CONTENT_ID_SCENARIO", "unavailable")
    context = _context(tmp_path)
    config = _config(
        content_id,
        content_id={
            "max_similarity": _THRESHOLD,
            "allow_unchecked_content_id": True,
        },
    )
    outcome = _run(context, config, _inputs(context))
    assert outcome.status is CubeOutcomeStatus.OK
    assert outcome.outputs["metadata"]["content_id"] == {
        "available": False,
        "checked": False,
        "similarity": None,
        "reason": "engine not connected",
        "max_similarity": _THRESHOLD,
    }


@pytest.mark.parametrize(
    "scenario",
    [
        "bad_json",
        "nonzero",
        "schema_string",
        "flags_mismatch",
        "similarity_high",
        "similarity_missing",
        "nan_similarity",
        "unchecked_similarity",
        "unchecked_no_reason",
        "reason_number",
        "not_object",
    ],
)
def test_content_id_failures_are_retry(
    tmp_path: Path,
    content_id: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    """A broken or contract-violating Content ID answer is retried, not rejected."""
    monkeypatch.setenv("CONTENT_ID_SCENARIO", scenario)
    context = _context(tmp_path)
    outcome = _run(context, _config(content_id), _inputs(context))
    assert outcome.status is CubeOutcomeStatus.RETRY
    assert (outcome.reason or "").strip()
    assert outcome.outputs == {}


def test_content_id_timeout_is_retry(
    tmp_path: Path,
    content_id: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hanging Content ID command is a temporary failure."""
    monkeypatch.setenv("CONTENT_ID_SCENARIO", "timeout")
    context = _context(tmp_path)
    config = _config(content_id, timeout_s=0.2)
    outcome = _run(context, config, _inputs(context))
    assert outcome.status is CubeOutcomeStatus.RETRY
    assert "0.2" in (outcome.reason or "")


def test_content_id_start_failure_is_retry(tmp_path: Path) -> None:
    """An executable that cannot start is a temporary failure."""
    context = _context(tmp_path)
    binary = tmp_path / "plain-file"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o644)
    outcome = _run(context, _config(binary), _inputs(context))
    assert outcome.status is CubeOutcomeStatus.RETRY
    assert "не запустился" in (outcome.reason or "")


@pytest.mark.parametrize(
    ("case", "mutate"),
    [
        ("status", lambda data: data.update(status="running")),
        ("qc_passed", lambda data: data.update(qc={"passed": False})),
        ("engine_version", lambda data: data.update(engine_version="")),
        ("seed", lambda data: data.update(seed=None)),
        ("effects", lambda data: data.update(effects=[])),
        ("output_sha256", lambda data: data.update(output_sha256="zzz")),
        ("schema_version", lambda data: data.update(schema_version=3)),
        ("schema_float", lambda data: data.update(schema_version=1.0)),
        ("schema_float_v2", lambda data: data.update(schema_version=2.0)),
        ("schema_list", lambda data: data.update(schema_version=[])),
        ("schema_object", lambda data: data.update(schema_version={})),
        ("schema_bool", lambda data: data.update(schema_version=True)),
    ],
)
def test_invalid_result_is_rejected(
    tmp_path: Path,
    content_id: Path,
    case: str,
    mutate: Any,
) -> None:
    """A result that is not a complete passed run rejects the candidate."""
    context = _context(tmp_path)
    result = _result()
    mutate(result)
    outcome = _run(context, _config(content_id), _inputs(context, result=result))
    assert outcome.status is CubeOutcomeStatus.REJECTED, case
    assert (outcome.reason or "").strip()
    assert outcome.outputs == {}


def test_output_sha256_mismatch_is_rejected(
    tmp_path: Path,
    content_id: Path,
) -> None:
    """result.output_sha256 that disagrees with provenance rejects the candidate."""
    context = _context(tmp_path)
    result = _result()
    result["output_sha256"] = _sha(b"another")
    metadata = _metadata()
    metadata["copy_sha256"] = _sha(b"another")
    outcome = _run(
        context,
        _config(content_id),
        _inputs(context, metadata=metadata, result=result),
    )
    assert outcome.status is CubeOutcomeStatus.REJECTED
    assert "copy_sha256" in (outcome.reason or "")


@pytest.mark.parametrize(
    ("case", "mutate"),
    [
        ("copy_id", lambda data: data.update(copy_id="")),
        ("copy_index_zero", lambda data: data.update(copy_index=0)),
        ("copy_index_bool", lambda data: data.update(copy_index=True)),
        ("source_sha256", lambda data: data.update(source_sha256="zzz")),
        ("copy_sha256", lambda data: data.update(copy_sha256="zzz")),
        ("engine_profile", lambda data: data.update(engine_profile=" ")),
        ("engine_version", lambda data: data.update(engine_version="engine-2")),
        ("recipe_version", lambda data: data.update(recipe_version="recipe-2")),
        ("seed", lambda data: data.update(seed=42)),
        (
            "effects",
            lambda data: data.update(effects=[{"name": "blur", "opacity": 0.5}]),
        ),
        ("qc", lambda data: data.update(qc=None)),
    ],
)
def test_invalid_metadata_is_rejected(
    tmp_path: Path,
    content_id: Path,
    case: str,
    mutate: Any,
) -> None:
    """Incomplete or mismatched provenance rejects the candidate."""
    context = _context(tmp_path)
    metadata = _metadata()
    mutate(metadata)
    outcome = _run(
        context,
        _config(content_id),
        _inputs(context, metadata=metadata),
    )
    assert outcome.status is CubeOutcomeStatus.REJECTED, case
    assert (outcome.reason or "").strip()
    assert outcome.outputs == {}


def test_source_hash_mismatch_is_rejected(
    tmp_path: Path,
    content_id: Path,
) -> None:
    """A source whose hash differs from provenance rejects the candidate."""
    context = _context(tmp_path)
    metadata = _metadata()
    metadata["source_sha256"] = _sha(b"another-source")
    outcome = _run(context, _config(content_id), _inputs(context, metadata=metadata))
    assert outcome.status is CubeOutcomeStatus.REJECTED
    assert "source_sha256" in (outcome.reason or "")


def test_missing_source_is_rejected(
    tmp_path: Path,
    content_id: Path,
) -> None:
    """A missing source file rejects the candidate."""
    context = _context(tmp_path)
    inputs = _inputs(context)
    (context.work_dir / "source.mp4").unlink()
    outcome = _run(context, _config(content_id), inputs)
    assert outcome.status is CubeOutcomeStatus.REJECTED
    assert "исходник" in (outcome.reason or "")


def test_missing_media_is_rejected(
    tmp_path: Path,
    content_id: Path,
) -> None:
    """A missing candidate file rejects the candidate."""
    context = _context(tmp_path)
    inputs = _inputs(context)
    (context.work_dir / "output.mp4").unlink()
    outcome = _run(context, _config(content_id), inputs)
    assert outcome.status is CubeOutcomeStatus.REJECTED
    assert "кандидат" in (outcome.reason or "")


def test_empty_media_is_rejected(
    tmp_path: Path,
    content_id: Path,
) -> None:
    """An empty candidate file rejects the candidate."""
    context = _context(tmp_path)
    inputs = _inputs(context)
    (context.work_dir / "output.mp4").write_bytes(b"")
    outcome = _run(context, _config(content_id), inputs)
    assert outcome.status is CubeOutcomeStatus.REJECTED
    assert "пуст" in (outcome.reason or "")


def test_missing_result_is_rejected(
    tmp_path: Path,
    content_id: Path,
) -> None:
    """A missing result document rejects the candidate."""
    context = _context(tmp_path)
    inputs = _inputs(context)
    (context.work_dir / "result.json").unlink()
    outcome = _run(context, _config(content_id), inputs)
    assert outcome.status is CubeOutcomeStatus.REJECTED
    assert "result uniq" in (outcome.reason or "")


@pytest.mark.parametrize("payload", ["{broken", "[]"])
def test_broken_result_is_rejected(
    tmp_path: Path,
    content_id: Path,
    payload: str,
) -> None:
    """A result that is not a JSON object rejects the candidate."""
    context = _context(tmp_path)
    inputs = _inputs(context)
    (context.work_dir / "result.json").write_text(payload, encoding="utf-8")
    outcome = _run(context, _config(content_id), inputs)
    assert outcome.status is CubeOutcomeStatus.REJECTED
    assert "result uniq" in (outcome.reason or "")


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"content_id": []},
        {"content_id": {}},
        {"content_id": {"max_similarity": 1.5}},
        {"content_id": {"max_similarity": -0.1}},
        {"content_id": {"max_similarity": True}},
        {"content_id": {"max_similarity": "0.3"}},
        {"content_id": {"max_similarity": _THRESHOLD, "max_copy_similarity": 0.9}},
        {"content_id": {"max_similarity": _THRESHOLD, "allow_unchecked_content_id": "yes"}},
        {"content_id": {"max_similarity": _THRESHOLD}, "timeout_s": 0},
        {"content_id": {"max_similarity": _THRESHOLD}, "timeout_s": "300"},
        {"content_id": {"max_similarity": _THRESHOLD}, "content_id_bin": ""},
    ],
)
def test_invalid_config_is_permanent(
    tmp_path: Path,
    content_id: Path,
    config: dict[str, Any],
) -> None:
    """Missing, malformed or unknown config values stop the batch permanently."""
    context = _context(tmp_path)
    _permanent(context, config)


@pytest.mark.parametrize("key", ["checks", "jade", "max_copy_similarity", "ffprobe"])
def test_forbidden_config_keys_are_permanent(
    tmp_path: Path,
    content_id: Path,
    key: str,
) -> None:
    """Profile checks, Jade, ffprobe and sibling limits are not part of the cube."""
    context = _context(tmp_path)
    _permanent(context, _config(content_id, **{key: True}))


def test_missing_binary_is_permanent(tmp_path: Path) -> None:
    """A Content ID executable that cannot be found stops the batch permanently."""
    context = _context(tmp_path)
    config = {
        "content_id": {"max_similarity": _THRESHOLD},
        "content_id_bin": "missing-content-id-376",
    }
    _permanent(context, config)


@pytest.mark.parametrize("label", ["media", "source", "result"])
def test_missing_input_is_permanent(
    tmp_path: Path,
    content_id: Path,
    label: str,
) -> None:
    """A missing mandatory input path stops the batch permanently."""
    context = _context(tmp_path)
    inputs = _inputs(context)
    inputs.pop(label)
    _permanent(context, _config(content_id), inputs)


def test_missing_metadata_input_is_permanent(
    tmp_path: Path,
    content_id: Path,
) -> None:
    """A missing provenance input stops the batch permanently."""
    context = _context(tmp_path)
    inputs = _inputs(context)
    inputs.pop("metadata")
    _permanent(context, _config(content_id), inputs)


@pytest.mark.parametrize("value", [None, ["copy-1"], "copy-1"])
def test_non_mapping_metadata_is_permanent(
    tmp_path: Path,
    content_id: Path,
    value: Any,
) -> None:
    """Provenance that is not a mapping stops the batch permanently."""
    context = _context(tmp_path)
    inputs = _inputs(context)
    inputs["metadata"] = value
    _permanent(context, _config(content_id), inputs)


@pytest.mark.parametrize("label", ["media", "source", "result"])
@pytest.mark.parametrize("value", ["../../escape.mp4", "bad\x00name.mp4", ""])
def test_unsafe_input_path_is_permanent(
    tmp_path: Path,
    content_id: Path,
    label: str,
    value: str,
) -> None:
    """A path outside the allowed roots or a malformed path stops the batch permanently."""
    context = _context(tmp_path)
    inputs = _inputs(context)
    inputs[label] = value
    _permanent(context, _config(content_id), inputs)
