"""Fake ``video-uniq-engine`` executable used by the uniq producer tests.

The script implements only the documented CLI and reads the scenario from
``FAKE_UNIQ_SCENARIO``. It never imports Content Factory, so the tests exercise
the same process boundary as the real engine.
"""

from __future__ import annotations

import sys
from pathlib import Path

_SCRIPT = r"""#!@@PYTHON@@
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from pathlib import Path

args = sys.argv[1:]
if args == ["profiles", "--json"]:
    print(json.dumps({"profiles": [{"id": "uniq/segment-speed-v1", "recipe_version": "recipe-1"}]}))
    raise SystemExit(0)
if not args or args[0] != "render":
    raise SystemExit(f"unexpected command: {args!r}")
if args[1:] == ["--help"]:
    print(
        "usage: render --input IN --output OUT --profile PROFILE "
        "--copy-index N --attempt N --result RESULT"
    )
    raise SystemExit(0)
options = {args[index]: args[index + 1] for index in range(1, len(args), 2)}
output = Path(options["--output"])
result = Path(options["--result"])
scenario = os.environ.get("FAKE_UNIQ_SCENARIO", "success")
copy_index = int(options["--copy-index"])
attempt = int(options["--attempt"])
argv_log = os.environ.get("FAKE_UNIQ_ARGV")
if argv_log:
    Path(argv_log).write_text(json.dumps(args), encoding="utf-8")
if scenario == "timeout":
    time.sleep(5)
payload = b"fake-mp4-" + str(copy_index).encode() + b"-" + str(attempt).encode()
output.parent.mkdir(parents=True, exist_ok=True)
output.write_bytes(payload)
digest = hashlib.sha256(payload).hexdigest()


def write_result(status="completed", schema_version=1, **extra):
    data = {
        "schema_version": schema_version,
        "status": status,
        "engine_version": "fake-1",
        "output_sha256": digest,
        "qc": {"passed": True, "checks": {"frames": 12}},
        "seed": copy_index * 100 + attempt,
        "recipe_version": "recipe-1",
        "effects": [{"name": "grain", "opacity": 0.1}],
        "params": {"crf": 18},
        "timings_ms": {"render": 5},
    }
    data.update(extra)
    result.parent.mkdir(parents=True, exist_ok=True)
    result.write_text(json.dumps(data), encoding="utf-8")


if scenario == "success":
    write_result()
elif scenario == "v2_success":
    write_result(schema_version=2, vendor={"engine": "fake"})
elif scenario == "crash_after_output":
    write_result()
    os._exit(9)
elif scenario == "qc_failed":
    write_result(
        status="qc_failed",
        qc={"passed": False, "reason": "too similar"},
        error="QC не пройден",
    )
elif scenario == "v2_qc_failed":
    write_result(
        status="qc_failed",
        schema_version=2,
        qc={"passed": False, "reason": "too similar"},
        error={"code": "qc_similar", "message": "QC не пройден", "retryable": True},
    )
elif scenario == "malformed":
    result.parent.mkdir(parents=True, exist_ok=True)
    result.write_text("{not-json", encoding="utf-8")
elif scenario == "failed":
    write_result(status="failed", error="временный сбой ffmpeg")
elif scenario == "v2_failed":
    write_result(
        status="failed",
        schema_version=2,
        error={"code": "ffmpeg_transient", "message": "временный сбой ffmpeg", "retryable": True},
    )
elif scenario == "permanent":
    write_result(status="failed", error="unknown effect", error_code="unknown_effect")
elif scenario == "v2_permanent":
    write_result(
        status="failed",
        schema_version=2,
        error={"code": "unknown_profile", "message": "движок не знает выбранный профиль"},
    )
elif scenario == "bad_schema":
    write_result(schema_version=999)
elif scenario == "sha_mismatch":
    write_result(output_sha256="0" * 64)
elif scenario == "empty":
    output.write_bytes(b"")
    write_result()
else:
    raise SystemExit(f"unknown scenario: {scenario}")
"""


def install(path: Path, scenario: str) -> Path:
    """Write the fake executable and return its path.

    Args:
        path: Destination of the executable.
        scenario: Scenario selected through ``FAKE_UNIQ_SCENARIO``.

    Returns:
        The executable path with the execute bit set.
    """
    del scenario
    path.write_text(_SCRIPT.replace("@@PYTHON@@", sys.executable), encoding="utf-8")
    path.chmod(0o755)
    return path


_CONTENT_ID_SCRIPT = r"""#!@@PYTHON@@
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
argv_log = os.environ.get("FAKE_CONTENT_ID_ARGV")
if argv_log:
    Path(argv_log).write_text(json.dumps(args), encoding="utf-8")
if not args or args[0] != "check":
    raise SystemExit(f"unexpected command: {args!r}")
options = {}
index = 1
while index < len(args):
    if args[index] == "--json":
        index += 1
        continue
    if index + 1 < len(args):
        options[args[index]] = args[index + 1]
        index += 2
    else:
        index += 1
original = options.get("--original", "")
candidate = options.get("--candidate", "")
scenario = os.environ.get("FAKE_CONTENT_ID_SCENARIO", "checked")
if scenario == "stub":
    print(
        json.dumps(
            {
                "schema_version": 1,
                "available": False,
                "checked": False,
                "similarity": None,
                "reason": "content_id_engine_not_connected",
            }
        )
    )
    raise SystemExit(0)
if scenario == "exit":
    print("content-id failed", file=sys.stderr)
    raise SystemExit(2)
if scenario == "bad_json":
    print("{not-json")
    raise SystemExit(0)
if scenario == "invalid_contract":
    print(
        json.dumps(
            {
                "schema_version": 1,
                "available": True,
                "checked": False,
                "similarity": None,
                "reason": "broken",
            }
        )
    )
    raise SystemExit(0)
if os.environ.get("FAKE_CONTENT_ID_REQUIRE_FILES"):
    for option in (original, candidate):
        if not Path(option).is_file():
            print(f"missing file: {option}", file=sys.stderr)
            raise SystemExit(3)
mapping = os.environ.get("FAKE_CONTENT_ID_MAP")
if mapping:
    values = json.loads(mapping)
    key = original if original in values else candidate
    if key in values:
        similarity = values[key]
    else:
        similarity = values.get("*", 0.1)
else:
    similarity = float(os.environ.get("FAKE_CONTENT_ID_SIMILARITY", "0.1"))
print(
    json.dumps(
        {
            "schema_version": 1,
            "available": True,
            "checked": True,
            "similarity": similarity,
            "reason": None,
        }
    )
)
"""


def install_content_id(path: Path, scenario: str = "checked") -> Path:
    """Write the fake ``content-id`` executable and return its path.

    Args:
        path: Destination of the executable.
        scenario: Scenario selected through ``FAKE_CONTENT_ID_SCENARIO``.

    Returns:
        The executable path with the execute bit set.
    """
    del scenario
    path.write_text(
        _CONTENT_ID_SCRIPT.replace("@@PYTHON@@", sys.executable),
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


__all__ = ["install", "install_content_id"]
