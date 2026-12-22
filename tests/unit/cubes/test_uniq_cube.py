"""Behaviour of the local ``uniq`` cube against a stub engine executable."""

from __future__ import annotations

import copy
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
from content_factory.services.cubes import UniqCube

_OWNER = "dating/profile_1"
_VARIANT = "variant-1"
_STUB = r"""#!@@PYTHON@@
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from pathlib import Path

args = sys.argv[1:]
scenario = os.environ.get("UNIQ_SCENARIO", "success")
log = os.environ.get("UNIQ_ARGS_LOG")
if log:
    Path(log).write_text(
        json.dumps({"argv": sys.argv, "cwd": os.getcwd()}),
        encoding="utf-8",
    )
if not args or args[0] != "render":
    raise SystemExit(2)
options = {args[index]: args[index + 1] for index in range(1, len(args), 2)}
output = Path(options["--output"])
result = Path(options["--result"])
copy_index = int(options["--copy-index"])
attempt = int(options["--attempt"])
if scenario == "timeout":
    time.sleep(2)
if scenario == "missing_result":
    raise SystemExit(0)
payload = b"stub-mp4-" + str(copy_index).encode() + b"-" + str(attempt).encode()
if scenario == "empty_output":
    payload = b""
if scenario != "missing_output":
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(payload)
digest = hashlib.sha256(payload).hexdigest()
if scenario == "nonzero":
    sys.stderr.write("engine exploded")
    raise SystemExit(5)
if scenario == "nonzero_malformed":
    result.parent.mkdir(parents=True, exist_ok=True)
    result.write_text("{broken", encoding="utf-8")
    raise SystemExit(2)


def write_result(status="completed", schema_version=1, **extra):
    data = {
        "schema_version": schema_version,
        "status": status,
        "engine_version": "stub-1",
        "recipe_version": "recipe-7",
        "output_sha256": digest,
        "seed": 41 + attempt,
        "effects": [{"name": "grain", "opacity": 0.1}],
        "params": {"crf": 20},
        "timings_ms": {"render": 3},
        "qc": {"passed": True, "checks": {"frames": 5}},
    }
    data.update(extra)
    if scenario == "missing_schema":
        data.pop("schema_version", None)
    result.parent.mkdir(parents=True, exist_ok=True)
    result.write_text(json.dumps(data), encoding="utf-8")


if scenario in {"success", "empty_output", "missing_schema"}:
    write_result()
elif scenario == "v1_string":
    write_result(schema_version="1")
elif scenario == "v2_int":
    write_result(schema_version=2)
elif scenario == "v2_string":
    write_result(schema_version="2")
elif scenario == "missing_field":
    write_result(engine_version=None)
elif scenario == "qc_not_passed":
    write_result(qc={"passed": False})
elif scenario == "sha_mismatch":
    write_result(output_sha256="0" * 64)
elif scenario == "malformed":
    result.parent.mkdir(parents=True, exist_ok=True)
    result.write_text("{broken", encoding="utf-8")
elif scenario == "missing_output":
    write_result()
elif scenario == "failed_v1":
    write_result(status="failed", error="временный сбой ffmpeg")
elif scenario == "failed_v2":
    write_result(
        status="failed",
        schema_version=2,
        error={"code": "ffmpeg_transient", "message": "временный сбой ffmpeg"},
    )
elif scenario == "failed_permanent_v1":
    write_result(status="failed", error="unknown effect", error_code="unknown_effect")
elif scenario == "failed_permanent_v1_code":
    write_result(status="failed", error="invalid_recipe")
elif scenario == "failed_permanent_v2":
    write_result(
        status="failed",
        schema_version=2,
        error={"code": "unknown_profile", "message": "движок не знает профиль"},
    )
elif scenario == "nonzero_permanent":
    write_result(status="failed", error="invalid job", error_code="invalid_job")
    raise SystemExit(3)
elif scenario == "qc_failed":
    write_result(status="qc_failed", qc={"passed": False}, error="too similar")
elif scenario == "bad_schema":
    write_result(schema_version=999)
elif scenario == "schema_bool":
    write_result(schema_version=True)
elif scenario == "schema_float":
    write_result(schema_version=1.0)
elif scenario == "schema_list":
    write_result(schema_version=[1])
elif scenario == "schema_object":
    write_result(schema_version={"version": 1})
elif scenario == "schema_null":
    write_result(schema_version=None)
elif scenario == "unknown_status":
    write_result(status="weird")
else:
    raise SystemExit(f"unknown scenario: {scenario}")
"""


class _Port:
    """In-memory durable state port recording every checkpoint."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.state: dict[str, Any] = {}
        self.reject = False

    def checkpoint(
        self,
        item_key: str,
        state: dict[str, Any],
        *,
        reason: str,
        event: str = "state",
        data: dict[str, Any] | None = None,
    ) -> bool:
        snapshot = copy.deepcopy(state)
        self.calls.append(
            {
                "item_key": item_key,
                "state": snapshot,
                "reason": reason,
                "event": event,
                "data": copy.deepcopy(data),
            }
        )
        if self.reject:
            return False
        self.state = snapshot
        return True


@pytest.fixture
def engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Install the stub engine executable and its argv log."""
    path = tmp_path / "fake-video-uniq-engine"
    path.write_text(_STUB.replace("@@PYTHON@@", sys.executable), encoding="utf-8")
    path.chmod(0o755)
    monkeypatch.setenv("UNIQ_ARGS_LOG", str(tmp_path / "argv.json"))
    monkeypatch.setenv("UNIQ_SCENARIO", "success")
    return path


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
        step_id="uniq",
        content_type="video",
    )


def _profile(context: CubeContext) -> Path:
    """Create the engine profile YAML inside the data directory."""
    path = context.data_dir / "uniq-engine.yaml"
    path.write_text("profile: segment-speed-v1\n", encoding="utf-8")
    return path


def _config(
    context: CubeContext,
    engine: Path,
    **extra: Any,
) -> dict[str, Any]:
    """Build a minimal valid cube config with optional overrides."""
    return {
        "engine_profile": _profile(context).name,
        "engine_bin": str(engine),
        **extra,
    }


def _source(context: CubeContext) -> Path:
    """Write the source video into work_dir and return its relative name."""
    (context.work_dir / "source.mp4").write_bytes(b"source-video")
    return Path("source.mp4")


def _run(
    context: CubeContext,
    config: dict[str, Any],
    *,
    port: _Port | None = None,
    state: dict[str, Any] | None = None,
    inputs: dict[str, Any] | None = None,
) -> tuple[CubeOutcome, _Port]:
    """Run one item through the cube and return its outcome and state port."""
    chosen_port = port or _Port()
    item = CubeItem(
        key="item-1",
        inputs={"media": "source.mp4"} if inputs is None else inputs,
        state={} if state is None else state,
    )
    bound = context.model_copy(update={"state": chosen_port})
    result = UniqCube().run([item], config, context=bound)
    assert len(result.outcomes) == 1
    return result.outcomes[0], chosen_port


def _copy_id(context: CubeContext, *, item_key: str = "item-1", copy_index: int = 1) -> str:
    """Return the expected stable identity of one copy."""
    text = f"{context.owner_id}:{context.variant_id}:{item_key}:{copy_index}"
    return hashlib.sha256(text.encode()).hexdigest()


def _argv(tmp_path: Path) -> dict[str, Any]:
    """Read the argv log written by the stub engine."""
    raw = json.loads((tmp_path / "argv.json").read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    return raw


def test_passport_is_local() -> None:
    """The uniq cube declares local work."""
    cube = UniqCube()
    assert cube.passport.name == "uniq"
    assert cube.passport.work_type is WorkType.LOCAL


def test_success_returns_outputs_and_metadata(tmp_path: Path, engine: Path) -> None:
    """A completed result yields absolute outputs and a provenance mapping."""
    context = _context(tmp_path)
    source = _source(context)
    outcome, _ = _run(
        context,
        _config(context, engine),
        inputs={"media": str(source), "copy_index": 2, "raw_id": "raw-9"},
    )
    assert outcome.status is CubeOutcomeStatus.OK
    copy_id = _copy_id(context, copy_index=2)
    attempt_dir = context.work_dir / "uniq" / copy_id[:16] / "attempt-1"
    output = attempt_dir / "output.mp4"
    assert outcome.outputs["media"] == str(output)
    assert outcome.outputs["result"] == str(attempt_dir / "result.json")
    assert outcome.outputs["source"] == str((context.work_dir / source).resolve())
    assert outcome.outputs["source_sha256"] == hashlib.sha256(b"source-video").hexdigest()
    assert outcome.outputs["raw_id"] == "raw-9"
    assert outcome.outputs["copy_id"] == copy_id
    assert outcome.outputs["copy_index"] == 2
    assert outcome.outputs["attempt"] == 1
    assert outcome.outputs["output_sha256"] == hashlib.sha256(output.read_bytes()).hexdigest()
    assert outcome.outputs["engine_version"] == "stub-1"
    assert outcome.outputs["recipe_version"] == "recipe-7"
    assert outcome.outputs["seed"] == 42
    assert outcome.outputs["qc_passed"] is True
    metadata = outcome.outputs["metadata"]
    assert isinstance(metadata, dict)
    assert metadata["source"] == outcome.outputs["source"]
    assert metadata["copy_sha256"] == outcome.outputs["output_sha256"]
    assert metadata["engine_profile"] == str((context.data_dir / "uniq-engine.yaml").resolve())
    assert metadata["status"] == "completed"
    assert metadata["qc"] == {"passed": True, "checks": {"frames": 5}}
    assert not (context.data_dir / "raw").exists()


def test_success_argv_and_durable_state(tmp_path: Path, engine: Path) -> None:
    """The engine gets the documented argv in the attempt directory."""
    context = _context(tmp_path)
    source = _source(context)
    config = _config(context, engine)
    port = _Port()
    outcome, _ = _run(
        context,
        config,
        port=port,
        inputs={"media": str(source), "copy_index": 2, "raw_id": "raw-9"},
    )
    assert outcome.status is CubeOutcomeStatus.OK
    copy_id = _copy_id(context, copy_index=2)
    attempt_dir = context.work_dir / "uniq" / copy_id[:16] / "attempt-1"
    output = attempt_dir / "output.mp4"
    result = attempt_dir / "result.json"
    profile = str((context.data_dir / "uniq-engine.yaml").resolve())
    assert port.state["uniq"]["status"] == "completed"
    assert port.state["uniq"]["attempt"] == 1
    assert port.state["uniq"]["copy_id"] == copy_id
    assert port.state["uniq"]["output_sha256"] == outcome.outputs["output_sha256"]
    assert port.calls[0]["state"]["uniq"]["status"] == "running"
    assert port.calls[0]["state"]["uniq"]["attempt"] == 1
    assert port.calls[-1]["state"]["uniq"]["status"] == "completed"
    logged = _argv(tmp_path)
    assert logged["cwd"] == str(attempt_dir)
    expected = [
        "render",
        "--input",
        str((context.work_dir / source).resolve()),
        "--output",
        str(output),
        "--profile",
        profile,
        "--copy-index",
        "2",
        "--attempt",
        "1",
        "--result",
        str(result),
    ]
    assert logged["argv"] == [str(Path(config["engine_bin"]).resolve()), *expected]


def test_success_without_raw_id_has_no_raw_id_output(tmp_path: Path, engine: Path) -> None:
    """The optional raw_id input stays out of outputs when it is absent."""
    context = _context(tmp_path)
    _source(context)
    outcome, _ = _run(context, _config(context, engine))
    assert outcome.status is CubeOutcomeStatus.OK
    assert "raw_id" not in outcome.outputs


@pytest.mark.parametrize("scenario", ["v1_string", "v2_int", "v2_string"])
def test_supported_schema_versions(
    tmp_path: Path, engine: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    """Both schema versions and their string forms are accepted."""
    monkeypatch.setenv("UNIQ_SCENARIO", scenario)
    context = _context(tmp_path)
    _source(context)
    outcome, _ = _run(context, _config(context, engine))
    assert outcome.status is CubeOutcomeStatus.OK
    assert outcome.outputs["qc_passed"] is True


def test_relative_engine_bin_is_resolved_from_data_dir(tmp_path: Path, engine: Path) -> None:
    """A relative executable path is resolved against data_dir, not the attempt cwd."""
    context = _context(tmp_path)
    _source(context)
    local_engine = context.data_dir / "bin" / "engine"
    local_engine.parent.mkdir()
    local_engine.write_bytes(engine.read_bytes())
    local_engine.chmod(0o755)
    config = {
        "engine_profile": _profile(context).name,
        "engine_bin": str(local_engine.relative_to(context.data_dir)),
    }
    outcome, _ = _run(context, config)
    assert outcome.status is CubeOutcomeStatus.OK
    assert Path(_argv(tmp_path)["argv"][0]).resolve() == local_engine.resolve()


def test_engine_bin_defaults_to_environment(
    tmp_path: Path, engine: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without engine_bin the cube reads GENERATOR_UNIQ_EXECUTABLE."""
    monkeypatch.setenv("GENERATOR_UNIQ_EXECUTABLE", str(engine))
    context = _context(tmp_path)
    _source(context)
    outcome, _ = _run(context, {"engine_profile": _profile(context).name})
    assert outcome.status is CubeOutcomeStatus.OK
    assert Path(_argv(tmp_path)["argv"][0]).resolve() == engine.resolve()


def test_retry_then_next_attempt(
    tmp_path: Path, engine: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transient failure keeps the attempt and the next run uses attempt 2."""
    context = _context(tmp_path)
    source = _source(context)
    config = _config(context, engine)
    monkeypatch.setenv("UNIQ_SCENARIO", "failed_v1")
    port = _Port()
    first, _ = _run(context, config, port=port)
    assert first.status is CubeOutcomeStatus.RETRY
    assert first.reason
    assert port.state["uniq"]["attempt"] == 1
    monkeypatch.setenv("UNIQ_SCENARIO", "success")
    second, _ = _run(context, config, port=port, state=port.state)
    assert second.status is CubeOutcomeStatus.OK
    assert second.outputs["attempt"] == 2
    assert second.outputs["source"] == str((context.work_dir / source).resolve())
    attempt_root = context.work_dir / "uniq" / _copy_id(context)[:16]
    assert (attempt_root / "attempt-1").is_dir()
    assert (attempt_root / "attempt-2").is_dir()


def test_exhausted_attempts_reject_without_engine(tmp_path: Path, engine: Path) -> None:
    """A persisted attempt at the budget rejects the item before any run."""
    context = _context(tmp_path)
    _source(context)
    state = {"uniq": {"attempt": 3}}
    outcome, port = _run(
        context,
        _config(context, engine),
        state=state,
        port=_Port(),
    )
    assert outcome.status is CubeOutcomeStatus.REJECTED
    assert outcome.reason
    assert port.calls == []
    assert not (tmp_path / "argv.json").exists()


def test_last_attempt_failure_is_rejected(
    tmp_path: Path, engine: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure on the final allowed attempt rejects instead of retrying."""
    monkeypatch.setenv("UNIQ_SCENARIO", "failed_v1")
    context = _context(tmp_path)
    _source(context)
    outcome, _ = _run(context, _config(context, engine, max_attempts=1))
    assert outcome.status is CubeOutcomeStatus.REJECTED
    assert outcome.reason


def test_crashed_attempt_directory_is_not_reused(tmp_path: Path, engine: Path) -> None:
    """An increased checkpointed attempt starts a fresh directory."""
    context = _context(tmp_path)
    source = _source(context)
    copy_id = _copy_id(context)
    stale_dir = context.work_dir / "uniq" / copy_id[:16] / "attempt-1"
    stale_dir.mkdir(parents=True)
    stale_output = stale_dir / "output.mp4"
    stale_output.write_bytes(b"stale")
    outcome, port = _run(
        context,
        _config(context, engine),
        state={"uniq": {"attempt": 1, "copy_id": copy_id}},
    )
    assert outcome.status is CubeOutcomeStatus.OK
    assert outcome.outputs["attempt"] == 2
    assert outcome.outputs["media"] == str(stale_dir.parent / "attempt-2" / "output.mp4")
    assert stale_output.read_bytes() == b"stale"
    assert port.state["uniq"]["attempt"] == 2
    assert outcome.outputs["source"] == str((context.work_dir / source).resolve())


def test_copy_id_is_stable_and_copy_index_sensitive(tmp_path: Path, engine: Path) -> None:
    """The same logical copy keeps its id while another index changes it."""
    context = _context(tmp_path)
    _source(context)
    config = _config(context, engine)
    first, _ = _run(context, config)
    second, _ = _run(context, config, port=_Port())
    assert first.outputs["copy_id"] == second.outputs["copy_id"] == _copy_id(context)
    other, _ = _run(context, config, inputs={"media": "source.mp4", "copy_index": 2})
    assert other.outputs["copy_id"] == _copy_id(context, copy_index=2)
    assert other.outputs["copy_id"] != first.outputs["copy_id"]


def test_checkpoint_rejection_does_not_run_engine(tmp_path: Path, engine: Path) -> None:
    """A failed attempt checkpoint returns retry before the engine starts."""
    context = _context(tmp_path)
    _source(context)
    port = _Port()
    port.reject = True
    outcome, _ = _run(context, _config(context, engine), port=port)
    assert outcome.status is CubeOutcomeStatus.RETRY
    assert outcome.reason
    assert port.calls
    assert not (tmp_path / "argv.json").exists()


def test_missing_media_retries(tmp_path: Path, engine: Path) -> None:
    """An absent media file is a temporary input failure."""
    context = _context(tmp_path)
    outcome, _ = _run(context, _config(context, engine), inputs={"media": "missing.mp4"})
    assert outcome.status is CubeOutcomeStatus.RETRY
    assert outcome.reason


def test_media_symlink_escape_is_permanent(tmp_path: Path, engine: Path) -> None:
    """A media symlink pointing outside the roots is rejected permanently."""
    context = _context(tmp_path)
    outside = tmp_path / "outside.mp4"
    outside.write_bytes(b"outside")
    (context.work_dir / "link.mp4").symlink_to(outside)
    with pytest.raises(CubePermanentError):
        _run(context, _config(context, engine), inputs={"media": "link.mp4"})


def test_attempt_symlink_escape_is_permanent(tmp_path: Path, engine: Path) -> None:
    """A symlinked uniq directory cannot redirect attempt files outside work_dir."""
    context = _context(tmp_path)
    _source(context)
    outside = tmp_path / "outside-work"
    outside.mkdir()
    (context.work_dir / "uniq").symlink_to(outside)
    with pytest.raises(CubePermanentError):
        _run(context, _config(context, engine))
    assert not any(outside.iterdir())


@pytest.mark.parametrize(
    ("scenario", "extra"),
    [
        ("qc_failed", {}),
        ("failed_v1", {}),
        ("failed_v2", {}),
        ("malformed", {}),
        ("missing_result", {}),
        ("missing_output", {}),
        ("empty_output", {}),
        ("sha_mismatch", {}),
        ("qc_not_passed", {}),
        ("missing_field", {}),
        ("unknown_status", {}),
        ("nonzero", {}),
        ("nonzero_malformed", {}),
    ],
)
def test_temporary_failures_retry(
    tmp_path: Path,
    engine: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    extra: dict[str, Any],
) -> None:
    """Every documented temporary failure returns retry with a reason."""
    monkeypatch.setenv("UNIQ_SCENARIO", scenario)
    context = _context(tmp_path)
    _source(context)
    outcome, port = _run(context, _config(context, engine, max_attempts=3, **extra))
    assert outcome.status is CubeOutcomeStatus.RETRY
    assert outcome.reason
    assert port.state["uniq"]["status"] == "running"
    assert port.state["uniq"]["attempt"] == 1


def test_timeout_retries(tmp_path: Path, engine: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An engine that misses its timeout is a retry, not a permanent failure."""
    monkeypatch.setenv("UNIQ_SCENARIO", "timeout")
    context = _context(tmp_path)
    _source(context)
    outcome, _ = _run(context, _config(context, engine, timeout_s=0.2))
    assert outcome.status is CubeOutcomeStatus.RETRY
    assert "0.2" in (outcome.reason or "")


@pytest.mark.parametrize(
    "scenario",
    [
        "bad_schema",
        "missing_schema",
        "schema_bool",
        "schema_float",
        "schema_list",
        "schema_object",
        "schema_null",
        "failed_permanent_v1",
        "failed_permanent_v1_code",
        "failed_permanent_v2",
    ],
)
def test_permanent_results_raise(
    tmp_path: Path,
    engine: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    """An unsupported schema or a permanent engine code is permanent."""
    monkeypatch.setenv("UNIQ_SCENARIO", scenario)
    context = _context(tmp_path)
    _source(context)
    with pytest.raises(CubePermanentError):
        _run(context, _config(context, engine))


def test_nonzero_exit_with_permanent_result_raises(
    tmp_path: Path,
    engine: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-zero exit keeps the permanent code the engine wrote."""
    monkeypatch.setenv("UNIQ_SCENARIO", "nonzero_permanent")
    context = _context(tmp_path)
    _source(context)
    with pytest.raises(CubePermanentError):
        _run(context, _config(context, engine))


def _base_config(context: CubeContext, engine: Path) -> dict[str, Any]:
    """Return a config whose engine_profile exists in data_dir."""
    return {"engine_profile": _profile(context).name, "engine_bin": str(engine)}


@pytest.mark.parametrize(
    "override",
    [
        {"unknown": 1},
        {"engine_profile": None},
        {"engine_profile": "missing.yaml"},
        {"engine_profile": "."},
        {"timeout_s": 0},
        {"timeout_s": "10"},
        {"timeout_s": True},
        {"max_attempts": 0},
        {"max_attempts": "3"},
        {"max_attempts": 1.5},
        {"engine_bin": "no-such-uniq-engine-xyz"},
        {"engine_bin": "missing/engine"},
        {"engine_bin": ""},
    ],
)
def test_invalid_config_is_permanent(
    tmp_path: Path,
    engine: Path,
    override: dict[str, Any],
) -> None:
    """Bad config keys, values and missing executables fail permanently."""
    context = _context(tmp_path)
    _source(context)
    config = _base_config(context, engine)
    config.update(override)
    with pytest.raises(CubePermanentError):
        _run(context, config)


def test_symlink_engine_profile_is_permanent(tmp_path: Path, engine: Path) -> None:
    """The engine profile itself must not be a symlink."""
    context = _context(tmp_path)
    _source(context)
    config = _base_config(context, engine)
    real = context.data_dir / "real.yaml"
    real.write_text("profile: x\n", encoding="utf-8")
    profile = context.data_dir / "uniq-engine.yaml"
    profile.unlink()
    profile.symlink_to(real)
    with pytest.raises(CubePermanentError):
        _run(context, config)


def test_engine_profile_escape_is_permanent(tmp_path: Path, engine: Path) -> None:
    """A relative engine profile cannot leave data_dir."""
    context = _context(tmp_path)
    _source(context)
    (tmp_path / "outside.yaml").write_text("profile: x\n", encoding="utf-8")
    config = _base_config(context, engine)
    config["engine_profile"] = "../outside.yaml"
    with pytest.raises(CubePermanentError):
        _run(context, config)


@pytest.mark.parametrize(
    "inputs",
    [
        {"media": "source.mp4", "copy_index": 0},
        {"media": "source.mp4", "copy_index": "2"},
        {"media": "source.mp4", "copy_index": True},
        {"media": "source.mp4", "raw_id": 5},
        {"media": "source.mp4", "raw_id": "  "},
    ],
)
def test_invalid_inputs_are_permanent(
    tmp_path: Path,
    engine: Path,
    inputs: dict[str, Any],
) -> None:
    """Malformed copy_index and raw_id inputs are permanent."""
    context = _context(tmp_path)
    _source(context)
    with pytest.raises(CubePermanentError):
        _run(context, _base_config(context, engine), inputs=inputs)
