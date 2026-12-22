"""Queue and tick proof of the claim → uniq → uniq_qc → publish recipe."""

from __future__ import annotations

import hashlib
import json
import sys
import zipfile
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from tests.unit.common.profile_helpers import make_uniq_profile

from content_factory.config.settings import get_settings
from content_factory.constants import CONTENT_DIR, DB_DIR, DB_FILENAME
from content_factory.db import production_items as queue
from content_factory.db import raw_pool as raw_pool_db
from content_factory.db.connection import connect
from content_factory.db.item_queries import list_items
from content_factory.db.manifest import load_manifests
from content_factory.db.stock import list_available, load_uniqueization
from content_factory.flows.local_tick import flow as local_module
from content_factory.schemas.content.delivery import ContentType
from content_factory.services.cubes.runner import EnqueueItem, enqueue_items
from content_factory.services.delivery import deliver
from content_factory.services.delivery.selection import select_sources
from content_factory.services.profiles import get_profile, title_policy
from content_factory.services.steps.catalog import profile_variants

_OWNER = "dating/profile_1"
_VARIANT = "main"
_SUPPLIER = "feed"
_RAW_ID = "raw-1"
_STEPS = ("claim", "uniq", "uniq_qc", "sidecar", "publish")
_NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
_RAW_BYTES = b"original-video-bytes"
_MAX_SIMILARITY = 0.5

_ENGINE_STUB = r"""#!{python}
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

args = sys.argv[1:]
if not args or args[0] != "render":
    raise SystemExit(2)
options = {args[index]: args[index + 1] for index in range(1, len(args) - 1, 2)}
control_path = Path(__file__).with_name("engine-control.json")
control = json.loads(control_path.read_text(encoding="utf-8"))
if control.get("fail_renders", 0) > 0:
    control["fail_renders"] -= 1
    control_path.write_text(json.dumps(control), encoding="utf-8")
    sys.stderr.write("stub engine is unavailable")
    raise SystemExit(5)
output = Path(options["--output"])
result = Path(options["--result"])
attempt = int(options["--attempt"])
payload = b"unique-copy-video-" + str(attempt).encode()
output.parent.mkdir(parents=True, exist_ok=True)
output.write_bytes(payload)
data = {
    "schema_version": 2,
    "status": "completed",
    "engine_version": "stub-engine-1.0",
    "recipe_version": "stub-recipe-1",
    "output_sha256": hashlib.sha256(payload).hexdigest(),
    "seed": 7000 + attempt,
    "effects": [{"name": "grain", "opacity": 0.1}],
    "params": {"crf": 18},
    "timings_ms": {"render": 1},
    "qc": {"passed": True, "checks": {"frames": 3}},
}
result.parent.mkdir(parents=True, exist_ok=True)
result.write_text(json.dumps(data), encoding="utf-8")
"""

_CONTENT_ID_STUB = r"""#!{python}
from __future__ import annotations

import json
import sys
from pathlib import Path

control = json.loads(
    Path(__file__).with_name("content-id-control.json").read_text(encoding="utf-8")
)
data = {
    "schema_version": 1,
    "available": bool(control["checked"]),
    "checked": bool(control["checked"]),
    "similarity": control.get("similarity"),
    "reason": control.get("reason"),
}
sys.stdout.write(json.dumps(data))
"""

_RECIPE: Mapping[str, Any] = {
    "variants": {
        _VARIANT: {
            "type": "video",
            "steps": [
                {
                    "id": "claim",
                    "cube": "claim",
                    "config": {"supplier": _SUPPLIER, "variant": _VARIANT},
                },
                {
                    "id": "uniq",
                    "cube": "uniq",
                    "inputs": {
                        "media": {"$step": "claim", "output": "media"},
                        "raw_id": {"$step": "claim", "output": "raw_id"},
                        "copy_index": {"$step": "claim", "output": "claim_index"},
                    },
                    "config": {
                        "engine_profile": "engine/profile.yaml",
                        "engine_bin": "bin/uniq-engine",
                    },
                },
                {
                    "id": "uniq_qc",
                    "cube": "uniq_qc",
                    "inputs": {
                        "media": {"$step": "uniq", "output": "media"},
                        "source": {"$step": "uniq", "output": "source"},
                        "result": {"$step": "uniq", "output": "result"},
                        "metadata": {"$step": "uniq", "output": "metadata"},
                    },
                    "config": {
                        "content_id": {
                            "max_similarity": _MAX_SIMILARITY,
                            "allow_unchecked_content_id": False,
                        },
                        "content_id_bin": "bin/content-id",
                    },
                },
                {
                    "id": "sidecar",
                    "cube": "sidecar",
                    "inputs": {"media": {"$step": "uniq_qc", "output": "media"}},
                    "config": {"fields": {"type": "video", "language": "ru"}},
                },
                {
                    "id": "publish",
                    "cube": "publish",
                    "inputs": {
                        "media": {"$step": "uniq_qc", "output": "media"},
                        "sidecar": {"$step": "sidecar", "output": "sidecar"},
                        "uniq": {"$step": "uniq_qc", "output": "metadata"},
                    },
                    "config": {
                        "type": "video",
                        "niche": "dating",
                        "language": "ru",
                        "profile_id": _OWNER,
                        "origin": "uniqueization",
                    },
                },
            ],
        }
    }
}


@pytest.fixture(autouse=True)
def _flow_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _connection(data_dir: Path) -> Any:
    return connect(data_dir / DB_DIR / DB_FILENAME)


def _write_executable(path: Path, text: str) -> None:
    path.write_text(text.replace("{python}", sys.executable), encoding="utf-8")
    path.chmod(0o755)


def _setup_recipe(
    data_dir: Path,
    *,
    checked: bool = True,
    similarity: float | None = 0.1,
    reason: str | None = None,
    allow_unchecked: bool = False,
    fail_renders: int = 0,
) -> None:
    bin_dir = data_dir / "bin"
    bin_dir.mkdir(parents=True)
    _write_executable(bin_dir / "uniq-engine", _ENGINE_STUB)
    (bin_dir / "engine-control.json").write_text(
        json.dumps({"fail_renders": fail_renders}), encoding="utf-8"
    )
    _write_executable(bin_dir / "content-id", _CONTENT_ID_STUB)
    (bin_dir / "content-id-control.json").write_text(
        json.dumps(
            {
                "checked": checked,
                "similarity": similarity if checked else None,
                "reason": reason,
            }
        ),
        encoding="utf-8",
    )
    engine_dir = data_dir / "engine"
    engine_dir.mkdir()
    (engine_dir / "profile.yaml").write_text("name: integration\n", encoding="utf-8")

    recipe = json.loads(json.dumps(_RECIPE))
    recipe["variants"][_VARIANT]["steps"][2]["config"]["content_id"][
        "allow_unchecked_content_id"
    ] = allow_unchecked
    make_uniq_profile(
        data_dir,
        "dating",
        "profile_1",
        engine_profile="engine/profile.yaml",
        recipe=recipe,
        content_id={"max_similarity": _MAX_SIMILARITY},
    )

    source = data_dir / "raw" / _SUPPLIER / _VARIANT / "source.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(_RAW_BYTES)
    profile = get_profile(data_dir, _OWNER)
    connection = _connection(data_dir)
    try:
        raw_pool_db.insert_raw_item(
            connection,
            raw_id=_RAW_ID,
            supplier_id=_SUPPLIER,
            variant_id=_VARIANT,
            content_type="video",
            path=f"raw/{_SUPPLIER}/{_VARIANT}/source.mp4",
            meta={},
            now=_NOW,
        )
        enqueue_items(
            connection,
            profile.id,
            list(profile_variants(profile)),
            [EnqueueItem(item_key="item-1", inputs={})],
            _NOW,
            selected_variants=[_VARIANT],
        )
    finally:
        connection.close()


def _tick(data_dir: Path, step: str | None = None) -> str:
    return str(local_module.local_tick.fn(scheduled_tick=False, profile=_OWNER, step=step))


def _rows(
    data_dir: Path,
    step: str | None = None,
    status: str | None = None,
) -> list[queue.ProductionItem]:
    connection = _connection(data_dir)
    try:
        return list_items(connection, _OWNER, step_id=step, status=status)
    finally:
        connection.close()


def _single(data_dir: Path, step: str, status: str) -> queue.ProductionItem:
    rows = _rows(data_dir, step, status)
    assert len(rows) == 1, [(row.step_id, row.status, row.reason) for row in _rows(data_dir)]
    return rows[0]


def _raw_count(data_dir: Path) -> int:
    connection = _connection(data_dir)
    try:
        return raw_pool_db.count_raw_items(connection, supplier_id=_SUPPLIER)
    finally:
        connection.close()


def _claims(data_dir: Path) -> int:
    connection = _connection(data_dir)
    try:
        return raw_pool_db.count_claims(connection, _RAW_ID)
    finally:
        connection.close()


def _stock_counts(data_dir: Path) -> tuple[int, int, int]:
    connection = _connection(data_dir)
    try:
        stock = connection.execute("SELECT COUNT(*) FROM stock_items").fetchone()[0]
        uniqueization = connection.execute("SELECT COUNT(*) FROM stock_uniqueization").fetchone()[0]
        manifest = connection.execute("SELECT COUNT(*) FROM content_manifest").fetchone()[0]
        return int(stock), int(uniqueization), int(manifest)
    finally:
        connection.close()


def _content_files(data_dir: Path) -> list[Path]:
    content = data_dir / CONTENT_DIR
    if not content.exists():
        return []
    return sorted(path for path in content.rglob("*") if path.is_file())


def test_uniqueization_recipe_publishes_with_provenance_and_delivery(tmp_path: Path) -> None:
    _setup_recipe(tmp_path)
    source = tmp_path / "raw" / _SUPPLIER / _VARIANT / "source.mp4"
    source_sha256 = hashlib.sha256(_RAW_BYTES).hexdigest()

    assert _tick(tmp_path, "claim") == "done"
    claim = _single(tmp_path, "claim", "done")
    assert claim.outputs["raw_id"] == _RAW_ID
    assert claim.outputs["path"] == f"raw/{_SUPPLIER}/{_VARIANT}/source.mp4"
    assert claim.outputs["claim_index"] == 1
    assert claim.state["claim"]["raw_id"] == _RAW_ID
    assert claim.state["claim"]["claim_index"] == 1
    assert _claims(tmp_path) == 1
    assert _raw_count(tmp_path) == 1
    assert source.read_bytes() == _RAW_BYTES

    assert _tick(tmp_path, "uniq") == "done"
    uniq = _single(tmp_path, "uniq", "done")
    candidate = Path(uniq.outputs["media"])
    assert candidate.is_file()
    assert candidate.read_bytes() != _RAW_BYTES
    assert uniq.outputs["source"] == str(source.resolve())
    assert uniq.outputs["source_sha256"] == source_sha256
    assert uniq.outputs["output_sha256"] == hashlib.sha256(candidate.read_bytes()).hexdigest()
    assert uniq.outputs["metadata"]["qc"]["passed"] is True
    assert uniq.outputs["metadata"]["engine_version"] == "stub-engine-1.0"
    assert _raw_count(tmp_path) == 1
    assert _claims(tmp_path) == 1
    assert source.read_bytes() == _RAW_BYTES
    assert sorted(path.name for path in source.parent.iterdir()) == ["source.mp4"]

    assert _tick(tmp_path, "uniq_qc") == "done"
    qc = _single(tmp_path, "uniq_qc", "done")
    provenance = qc.outputs["metadata"]
    assert provenance["qc_passed"] is True
    assert provenance["source_sha256"] == source_sha256
    assert provenance["copy_sha256"] == uniq.outputs["output_sha256"]
    assert provenance["content_id"] == {
        "available": True,
        "checked": True,
        "similarity": 0.1,
        "reason": None,
        "max_similarity": _MAX_SIMILARITY,
    }

    assert _tick(tmp_path, "sidecar") == "done"
    sidecar_row = _single(tmp_path, "sidecar", "done")
    sidecar = Path(sidecar_row.outputs["sidecar"])
    assert sidecar == candidate.with_suffix(".json")
    assert json.loads(sidecar.read_text(encoding="utf-8")) == {
        "type": "video",
        "language": "ru",
    }

    assert _tick(tmp_path, "publish") == "done"
    published = _single(tmp_path, "publish", "done")
    media = Path(published.outputs["media"])
    published_sidecar = Path(published.outputs["sidecar"])
    relative = f"content/dating/ru/{media.name}"
    assert media == tmp_path / relative
    assert media.read_bytes() == candidate.read_bytes()
    assert published_sidecar == media.with_suffix(".json")
    assert sorted(path.name for path in media.parent.iterdir()) == [
        "output.json",
        "output.mp4",
    ]
    assert not list((tmp_path / CONTENT_DIR).rglob("*.uniq.json"))
    assert _content_files(tmp_path) == sorted((media, published_sidecar))

    db_path = tmp_path / DB_DIR / DB_FILENAME
    manifest = load_manifests(db_path, [relative])[relative]
    assert manifest.origin == "uniqueization"
    assert manifest.profile_id == _OWNER
    assert manifest.content_type == "video"
    assert manifest.theme == "dating"
    assert manifest.language == "ru"
    assert manifest.data["file"] == media.name
    assert manifest.data["copy_id"] == uniq.outputs["copy_id"]
    assert manifest.data["copy_index"] == 1
    assert manifest.data["source_sha256"] == source_sha256
    assert manifest.data["copy_sha256"] == uniq.outputs["output_sha256"]
    assert manifest.data["engine_version"] == "stub-engine-1.0"
    assert manifest.data["recipe_version"] == "stub-recipe-1"
    assert manifest.data["seed"] == 7001
    assert manifest.data["effects"] == [{"name": "grain", "opacity": 0.1}]
    assert manifest.data["content_id"] == provenance["content_id"]

    record = load_uniqueization(db_path, [relative])[relative]
    assert record.copy_id == uniq.outputs["copy_id"]
    assert record.copy_index == 1
    assert record.source_sha256 == source_sha256
    assert record.copy_sha256 == uniq.outputs["output_sha256"]
    assert record.engine_version == "stub-engine-1.0"
    assert record.recipe_version == "stub-recipe-1"
    assert record.seed == 7001
    assert record.effects == [{"name": "grain", "opacity": 0.1}]
    assert record.qc["engine"]["passed"] is True
    assert record.qc["content_id"]["checked"] is True
    assert record.qc["content_id"]["similarity"] == 0.1

    connection = _connection(tmp_path)
    try:
        rows = connection.execute(
            "SELECT path, language, niche, content_type, profile_id FROM stock_items"
        ).fetchall()
    finally:
        connection.close()
    assert [tuple(row) for row in rows] == [(relative, "ru", "dating", "video", _OWNER)]

    profile = get_profile(tmp_path, _OWNER)
    connection = _connection(tmp_path)
    try:
        available = list_available(
            connection,
            "ru",
            content_type=ContentType.VIDEO,
            profile_id=_OWNER,
        )
    finally:
        connection.close()
    assert available == [(relative, _OWNER)]
    assets = select_sources(
        [tmp_path / relative],
        1,
        db_path=db_path,
        data_dir=tmp_path,
        language="ru",
        profile_id=_OWNER,
        policy=title_policy(profile.delivery.title),
        content_type=ContentType.VIDEO,
    )
    assert len(assets) == 1
    assert assets[0].relative == relative
    assert assets[0].uniqueization is not None
    assert assets[0].uniqueization["copy_id"] == record.copy_id
    assert assets[0].uniqueization["copy_sha256"] == record.copy_sha256
    assert assets[0].uniqueization["qc"] == record.qc

    request_id = uuid4()
    archive = deliver(
        tmp_path,
        "ru",
        1,
        request_id,
        profile=_OWNER,
        retention_hours=24,
        now=_NOW,
    )
    assert archive is not None and archive.is_file()
    with zipfile.ZipFile(archive) as bundle:
        names = bundle.namelist()
        assert names == ["001.mp4", "001.json"]
        assert bundle.read("001.mp4") == candidate.read_bytes()
        assert not any(name.endswith(".uniq.json") for name in names)

    connection = _connection(tmp_path)
    try:
        snapshot_row = connection.execute(
            "SELECT path, uniqueization FROM delivery_manifest WHERE request_id = ?",
            (str(request_id),),
        ).fetchone()
    finally:
        connection.close()
    assert snapshot_row is not None
    assert snapshot_row[0] == relative
    snapshot = json.loads(snapshot_row[1])
    assert snapshot["copy_id"] == record.copy_id
    assert snapshot["source_sha256"] == source_sha256
    assert snapshot["qc"] == record.qc


@pytest.mark.parametrize(
    "verdict",
    [
        {"checked": True, "similarity": 0.9, "reason": None},
        {"checked": False, "similarity": None, "reason": "content-id is offline"},
    ],
    ids=["similarity-above-threshold", "unchecked-forbidden"],
)
def test_rejected_content_id_never_reaches_publish(
    tmp_path: Path,
    verdict: Mapping[str, Any],
) -> None:
    _setup_recipe(tmp_path, allow_unchecked=False, **verdict)

    for step in ("claim", "uniq"):
        assert _tick(tmp_path, step) == "done"
    assert _tick(tmp_path, "uniq_qc") == "partial"

    rejected = _single(tmp_path, "uniq_qc", "rejected")
    assert rejected.reason
    if verdict["checked"]:
        assert "0.9" in rejected.reason
    else:
        assert "content-id is offline" in rejected.reason

    assert _rows(tmp_path, "sidecar") == []
    assert _rows(tmp_path, "publish") == []
    assert _content_files(tmp_path) == []
    assert _stock_counts(tmp_path) == (0, 0, 0)
    assert _raw_count(tmp_path) == 1
    assert _claims(tmp_path) == 1


def test_unchecked_content_id_reason_is_stored_when_allowed(tmp_path: Path) -> None:
    _setup_recipe(
        tmp_path,
        checked=False,
        similarity=None,
        reason="content-id service unavailable",
        allow_unchecked=True,
    )

    for step in _STEPS:
        assert _tick(tmp_path, step) == "done"

    qc = _single(tmp_path, "uniq_qc", "done")
    content_id = qc.outputs["metadata"]["content_id"]
    assert content_id == {
        "available": False,
        "checked": False,
        "similarity": None,
        "reason": "content-id service unavailable",
        "max_similarity": _MAX_SIMILARITY,
    }

    published = _single(tmp_path, "publish", "done")
    relative = f"content/dating/ru/{Path(published.outputs['media']).name}"
    db_path = tmp_path / DB_DIR / DB_FILENAME
    manifest = load_manifests(db_path, [relative])[relative]
    assert manifest.origin == "uniqueization"
    assert manifest.data["content_id"] == content_id
    record = load_uniqueization(db_path, [relative])[relative]
    assert record.qc["content_id"]["checked"] is False
    assert record.qc["content_id"]["similarity"] is None
    assert record.qc["content_id"]["reason"] == "content-id service unavailable"
    assert _stock_counts(tmp_path) == (1, 1, 1)


def test_uniq_retry_keeps_single_raw_claim_and_single_stock_copy(tmp_path: Path) -> None:
    _setup_recipe(tmp_path, fail_renders=1)
    source = tmp_path / "raw" / _SUPPLIER / _VARIANT / "source.mp4"
    assert _tick(tmp_path, "claim") == "done"
    before = source.read_bytes()

    assert _tick(tmp_path, "uniq") == "retry"
    retried = _single(tmp_path, "uniq", "queued")
    assert retried.reason
    assert retried.state["uniq"]["attempt"] == 1
    assert _raw_count(tmp_path) == 1
    assert _claims(tmp_path) == 1
    assert source.read_bytes() == before
    assert sorted(path.name for path in source.parent.iterdir()) == ["source.mp4"]
    assert _rows(tmp_path, "uniq_qc") == []
    assert _content_files(tmp_path) == []

    assert _tick(tmp_path, "uniq") == "done"
    done = _single(tmp_path, "uniq", "done")
    assert done.state["uniq"]["attempt"] == 2
    attempts = sorted((tmp_path / "work" / "dating" / "profile_1" / "uniq").glob("*/attempt-*"))
    assert len(attempts) == 2
    assert _raw_count(tmp_path) == 1
    assert _claims(tmp_path) == 1
    assert source.read_bytes() == before
    assert sorted(path.name for path in source.parent.iterdir()) == ["source.mp4"]

    for step in ("uniq_qc", "sidecar", "publish"):
        assert _tick(tmp_path, step) == "done"
    assert _stock_counts(tmp_path) == (1, 1, 1)

    _tick(tmp_path, "uniq")
    _tick(tmp_path, "publish")
    assert len(_rows(tmp_path)) == len(_STEPS)
    assert len(_rows(tmp_path, "uniq")) == 1
    assert _stock_counts(tmp_path) == (1, 1, 1)
    assert _raw_count(tmp_path) == 1
    assert _claims(tmp_path) == 1
    assert source.read_bytes() == before
    assert sorted(path.name for path in source.parent.iterdir()) == ["source.mp4"]
