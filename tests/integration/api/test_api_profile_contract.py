"""Profile pipeline contract, legacy aliases and read-only settings API."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
from tests.unit.common.profile_helpers import add_profile, add_recipe_profile
from tests.unit.common.profile_text_helpers import (
    profile_db_id,
    seed_check,
    set_raw_reasoning_effort,
)

from content_factory.api.app import create_app
from content_factory.constants import PROFILES_DIR
from content_factory.schemas.generator.pipeline import ArtifactKind
from content_factory.services.generator.profiles import load_profile
from content_factory.services.production import metadata
from content_factory.services.production import qa as production_qa
from content_factory.services.production import registry as producer_registry
from content_factory.services.settings import overview as settings_overview

_TOKEN = "delivery-secret"
_PREFIX = "/api/v1/content/profiles"
_SETTINGS_PREFIX = "/api/v1/content/settings"


@pytest.fixture
def data_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point the app at a temporary data directory and configure a token."""
    for name in (
        "CONTENT_FACTORY_DATA_DIR",
        "CONTENT_FACTORY_DELIVERY_TOKEN",
        "GENERATOR_OUTPUT_DIR",
        "OPENAI_API_KEY",
        "VAST_API_TOKEN",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "CONTENT_FACTORY_DATABASE_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CONTENT_FACTORY_DELIVERY_TOKEN", _TOKEN)
    monkeypatch.setenv("GENERATOR_OUTPUT_DIR", str(tmp_path / "generated"))
    monkeypatch.delenv("CONTENT_FACTORY_PREFECT_CONFIG", raising=False)
    return tmp_path


def _client() -> TestClient:
    return TestClient(create_app())


def _headers(token: str | None = _TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token is not None else {}


def _get(
    client: TestClient,
    path: str,
    *,
    token: str | None = _TOKEN,
) -> httpx.Response:
    return client.get(path, headers=_headers(token))


def _full_profile(
    data_dir: Path,
    name: str = "dating/profile_1",
    **kwargs: Any,
) -> Path:
    """Create a recipe-only profile with the text assets the API exposes."""
    category, short = name.split("/", 1)
    extra = dict(kwargs.pop("extra", None) or {})
    production = kwargs.pop("production", None)
    variants = kwargs.pop("variants", None)
    checks = kwargs.pop("checks", None)
    profile_type = str(kwargs.pop("profile_type", "shorts"))
    values: dict[str, Any] = {
        "profile_type": profile_type,
        "method": str(kwargs.pop("method", "generation")),
        "pipeline": kwargs.pop("pipeline", ["generation", "text", "assembly"]),
        "width": kwargs.pop("width", 512),
        "height": kwargs.pop("height", 896),
        "audio": kwargs.pop("audio", True),
        "delivery": {
            "title": {
                "mode": "generated",
                "model": "profile-titles-model",
                "rules": "- Describe only what is visible in the frames.",
            }
        },
    }
    values.update(kwargs)
    values.update(extra)
    if variants is None:
        content_type = "photo" if profile_type == "posts" else "video"
        if production:
            first = production[0]
            if isinstance(first, dict) and first.get("type") in {"photo", "video"}:
                content_type = str(first["type"])
        variants = {
            "main": {
                "type": content_type,
                "steps": [{"id": "llm_step", "cube": "llm"}],
            }
        }
    directory = add_recipe_profile(
        data_dir,
        category,
        short,
        variants=variants,
        checks=checks,
        values=values,
    )
    (directory / "prompt_template.txt").write_text(
        "A {age}-year-old woman, {hair_color_text}, {pose_text}.",
        encoding="utf-8",
    )
    (directory / "text_prompt.txt").write_text("Сгенерируй текст карточки.", encoding="utf-8")
    (directory / "negative_prompt.txt").write_text("blurry, low quality", encoding="utf-8")
    (directory / "looks.yaml").write_text(
        yaml.safe_dump(
            {
                "looks": [
                    {
                        "id": f"c{index:02d}",
                        "age": 25 + index,
                        "hair_color_text": "dark brown",
                        "pose_text": "standing still",
                    }
                    for index in range(1, 4)
                ]
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    if values.get("audio"):
        audio_dir = directory / str(values.get("audio_dir") or "audio")
        audio_dir.mkdir(parents=True, exist_ok=True)
        (audio_dir / "neutral_1.mp3").write_bytes(b"track")
    return directory


class _FakeProducer:
    """Minimal video producer for dynamic registration tests."""

    @property
    def supported_outputs(self) -> frozenset[ArtifactKind]:
        return frozenset({ArtifactKind.VIDEO})

    def plan_layer(self, layer: Any, context: Any) -> tuple[Any, ...]:
        del layer, context
        return ()

    def produce_layer(self, layer: Any, inputs: Any, context: Any) -> tuple[Any, ...]:
        del layer, inputs, context
        return ()


def _stage(pipeline: list[dict[str, Any]], stage_id: str) -> dict[str, Any]:
    return next(stage for stage in pipeline if stage["id"] == stage_id)


def test_detail_exposes_ordered_pipeline_stages_and_checks_for_shorts(
    data_dir: Path,
) -> None:
    _full_profile(data_dir)
    client = _client()

    canonical = _get(client, f"{_PREFIX}/profile_1")
    legacy = _get(client, f"{_PREFIX}/dating/profile_1")

    assert canonical.status_code == 200
    assert legacy.status_code == 200
    body = canonical.json()
    assert body == legacy.json()
    assert body["id"] == body["canonical_id"] == "profile_1"
    assert body["legacy_id"] == "dating/profile_1"
    assert body["preview_url"] == f"{_PREFIX}/profile_1/preview"
    assert body["pipeline"] == ["generation", "text", "assembly"]
    assert body["pipeline_blocks"] == body["pipeline"]
    assert body["pipeline_stages"] == body["stages"]
    assert [stage["id"] for stage in body["stages"]] == [
        "generation",
        "text",
        "assembly",
    ]
    for stage in body["stages"]:
        assert stage["block"] == stage["id"]
        assert stage["name"]
        assert stage["description"]
        assert stage["flow"]
        assert stage["producer_flow"]
        assert stage["mode"] in {"manual", "auto"}
        assert stage["schedule"]
        assert stage["tick"]
        assert stage["schedule_status"] == "known"
        assert isinstance(stage["rules"], list)
        assert "prompt_links" in stage
        assert "rubric_links" in stage

    generation = _stage(body["stages"], "generation")
    assert generation["producer"] is None
    assert generation["producers"] == []
    assert generation["producer_metadata"] is None
    assert generation["flow"] == "profile_refill"
    assert generation["schedule"] == "*/15 * * * *"
    assert generation["mode"] == "manual"
    assert generation["prompts"] == []
    assert generation["checks"] == []
    assert generation["thresholds"]["width"] == 512
    assert generation["thresholds"]["height"] == 896
    assert generation["thresholds"]["audio_tracks"] == 1

    text = _stage(body["stages"], "text")
    assert text["flow"] == "text_batch"
    assert text["schedule"] == "*/10 * * * *"
    assert text["mode"] == "auto"
    assert text["checks"] == []

    assembly = _stage(body["stages"], "assembly")
    assert assembly["flow"] == "assembly_batch"
    assert assembly["schedule"] == "*/10 * * * *"
    checks = {check["id"]: check for check in assembly["checks"]}
    assert set(checks) == {"titles"}
    assert checks["titles"]["min_length"] == 15
    assert checks["titles"]["max_length"] == 70
    assert checks["titles"]["min_words"] == 2
    assert checks["titles"]["max_words"] == 7
    assert checks["titles"]["engine"] == "llm-vision"
    assert checks["titles"]["vision"] is True
    assert checks["titles"]["flow"] == "titles"
    assert checks["titles"]["prefect_deployment"] == "titles"
    assert checks["titles"]["schedule"] == "*/10 * * * *"
    assert checks["titles"]["tick"] == "*/10 * * * *"
    assert checks["titles"]["mode"] == "auto"
    assert checks["titles"]["schedule_status"] == "known"

    assert body["production"] == []
    recipe = body["recipe"]
    assert [variant["id"] for variant in recipe["variants"]] == ["main"]
    assert recipe["variants"][0]["type"] == "video"
    assert [(step["id"], step["cube"]) for step in recipe["variants"][0]["steps"]] == [
        ("llm_step", "llm")
    ]


def test_titles_metadata_uses_own_flow_and_schedule_when_assembly_is_manual(
    data_dir: Path,
) -> None:
    _full_profile(data_dir, "dating/profile_1")
    client = _client()
    changed = client.put(
        "/api/v1/production/profiles/profile_1/mode",
        json={"mode": "manual"},
        headers=_headers(),
    )
    assert changed.status_code == 200

    response = _get(client, f"{_PREFIX}/profile_1")

    assert response.status_code == 200
    body = response.json()
    assembly = _stage(body["stages"], "assembly")
    assert assembly["mode"] == "auto"
    assert assembly["flow"] == "assembly_batch"
    checks = {check["id"]: check for check in assembly["checks"]}
    titles = checks["titles"]
    assert titles["flow"] == "titles"
    assert titles["prefect_deployment"] == "titles"
    assert titles["schedule"] == "*/10 * * * *"
    assert titles["tick"] == "*/10 * * * *"
    assert titles["mode"] == "auto"
    assert titles["schedule_status"] == "known"


def test_titles_check_keeps_unknown_schedule_when_its_deployment_is_missing(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _full_profile(data_dir, "dating/profile_1")
    prefect_config = data_dir / "prefect.yaml"
    prefect_config.write_text(
        "deployments:\n"
        "  - name: assembly_batch\n"
        "    entrypoint: src/content_factory/flows/assembly_batch/flow.py:assembly_batch\n"
        "    schedules:\n"
        "      - slug: hourly\n"
        '        cron: "0 * * * *"\n'
        "        timezone: UTC\n"
        "        active: false\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("CONTENT_FACTORY_PREFECT_CONFIG", str(prefect_config))

    response = _get(_client(), f"{_PREFIX}/profile_1")

    assert response.status_code == 200
    body = response.json()
    assembly = _stage(body["stages"], "assembly")
    assert assembly["flow"] == "assembly_batch"
    assert assembly["schedule"] == "0 * * * *"
    assert assembly["active"] is False
    assert assembly["schedule_status"] == "known"
    titles = next(check for check in assembly["checks"] if check["id"] == "titles")
    assert titles["flow"] == "titles"
    assert titles["prefect_deployment"] == "titles"
    assert titles["schedule"] is None
    assert titles["cron"] is None
    assert titles["tick"] is None
    assert titles["active"] is None
    assert titles["schedule_active"] is None
    assert titles["schedule_status"] == "unknown"


def test_existing_legacy_profiles_resolve_by_canonical_and_legacy_ids(
    data_dir: Path,
) -> None:
    _full_profile(data_dir, "dating/profile_1")
    _full_profile(data_dir, "dating/profile_2")
    _full_profile(data_dir, "psychology/profile_9")
    client = _client()

    for legacy, canonical in (
        ("dating/profile_1", "profile_1"),
        ("dating/profile_2", "profile_2"),
        ("psychology/profile_9", "profile_9"),
    ):
        by_canonical = _get(client, f"{_PREFIX}/{canonical}")
        by_legacy = _get(client, f"{_PREFIX}/{legacy}")
        assert by_canonical.status_code == 200
        assert by_legacy.status_code == 200
        assert by_canonical.json()["id"] == canonical
        assert by_canonical.json()["legacy_id"] == legacy
        assert by_legacy.json()["id"] == canonical
        assert by_legacy.json()["legacy_id"] == legacy


def test_unknown_profile_id_returns_clear_error(data_dir: Path) -> None:
    _full_profile(data_dir, "dating/profile_1")
    client = _client()

    for profile_id in ("profile_999", "dating/missing"):
        response = _get(client, f"{_PREFIX}/{profile_id}")

        assert response.status_code == 404
        assert response.json() == {"detail": "profile not found"}
    unsafe = _get(client, f"{_PREFIX}/../escape/profile_1")
    assert unsafe.status_code in {404, 422}


def test_posts_profile_pipeline_has_no_image_prompts_or_vision_qa(
    data_dir: Path,
) -> None:
    _full_profile(
        data_dir,
        "dating/posts_1",
        profile_type="posts",
        method="programmatic",
        pipeline=["generation", "text", "assembly"],
        production=[{"producer": "card", "type": "photo", "qa": ["image"]}],
        width=1080,
        height=1350,
    )
    client = _client()

    response = _get(client, f"{_PREFIX}/dating/posts_1")

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == "profile_1"
    assert body["outputs"] == ["photo"]
    assert body["pipeline"] == ["generation", "text", "assembly"]
    generation = _stage(body["stages"], "generation")
    assert generation["producer"] is None
    assert generation["prompts"] == []
    assert generation["producer_metadata"] is None
    assert generation["checks"] == []

    text = _stage(body["stages"], "text")
    assert text["checks"] == []

    assembly = _stage(body["stages"], "assembly")
    checks = {check["id"]: check for check in assembly["checks"]}
    assert "check_image" not in checks
    assert "sidecar" in checks
    assert checks["sidecar"]["vision"] is False
    assert all(check["vision"] is False for stage in body["stages"] for check in stage["checks"])
    assert [variant["type"] for variant in body["recipe"]["variants"]] == ["photo"]


@pytest.mark.parametrize("name", ["prompts", "preview"])
def test_legacy_detail_route_is_not_shadowed_by_flat_subresources(
    data_dir: Path,
    name: str,
) -> None:
    _full_profile(data_dir, f"dating/{name}")
    client = _client()

    legacy = _get(client, f"{_PREFIX}/dating/{name}")

    assert legacy.status_code == 200
    body = legacy.json()
    assert body["legacy_id"] == f"dating/{name}"
    assert body["id"] == body["canonical_id"]
    canonical_id = body["canonical_id"]
    canonical_prompts = _get(client, f"{_PREFIX}/{canonical_id}/prompts")
    canonical_preview = _get(client, f"{_PREFIX}/{canonical_id}/preview")
    assert canonical_prompts.status_code == 200
    assert canonical_preview.status_code == 404
    assert canonical_preview.json() == {"detail": "preview not found"}


def test_canonical_and_legacy_routes_share_prompts_and_patch(data_dir: Path) -> None:
    _full_profile(data_dir, "dating/profile_1")
    client = _client()

    canonical_prompts = _get(client, f"{_PREFIX}/profile_1/prompts")
    legacy_prompts = _get(client, f"{_PREFIX}/dating/profile_1/prompts")
    assert canonical_prompts.status_code == 200
    assert legacy_prompts.status_code == 200
    assert canonical_prompts.json() == legacy_prompts.json()

    patched = client.patch(
        f"{_PREFIX}/profile_1",
        json={"mode": "auto"},
        headers=_headers(),
    )
    assert patched.status_code == 200
    assert patched.json()["id"] == "profile_1"
    assert patched.json()["canonical_id"] == "profile_1"
    assert patched.json()["legacy_id"] == "dating/profile_1"
    legacy = _get(client, f"{_PREFIX}/dating/profile_1")
    assert legacy.status_code == 200
    assert legacy.json()["mode"] == "auto"


def test_preview_without_media_returns_404_for_canonical_and_legacy_ids(
    data_dir: Path,
) -> None:
    add_profile(data_dir, "dating", "profile_1")
    client = _client()

    canonical = _get(client, f"{_PREFIX}/profile_1/preview")
    legacy = _get(client, f"{_PREFIX}/dating/profile_1/preview")

    assert canonical.status_code == 404
    assert canonical.json() == {"detail": "preview not found"}
    assert legacy.status_code == 404
    assert legacy.json() == {"detail": "preview not found"}


def test_audio_true_with_default_and_custom_audio_dir(data_dir: Path) -> None:
    _full_profile(data_dir, "dating/profile_1")
    _full_profile(data_dir, "dating/profile_2", extra={"audio_dir": "music"})
    client = _client()

    default_body = _get(client, f"{_PREFIX}/profile_1").json()
    custom_body = _get(client, f"{_PREFIX}/profile_2").json()

    assert default_body["audio"] is True
    assert custom_body["audio"] is True
    assert default_body["settings"]["video"]["audio_tracks"] == 1
    assert custom_body["settings"]["video"]["audio_tracks"] == 1
    assert _stage(default_body["stages"], "generation")["thresholds"]["audio_tracks"] == 1
    assert _stage(custom_body["stages"], "generation")["thresholds"]["audio_tracks"] == 1


def test_dynamic_registered_stage_and_check_appear_in_profile_api(
    data_dir: Path,
) -> None:
    try:
        production_qa.register("smoke_check", production_qa.QA_SOURCE)
        metadata.register_check_metadata(
            "smoke_check",
            name="Smoke check",
            description="Smoke QA check metadata",
            stage="source",
            engine="python",
            rules=["smoke check rule"],
            thresholds={"smoke": True},
        )
        producer_registry.register("smoke_producer", _FakeProducer)
        metadata.register_producer_metadata(
            "smoke_producer",
            name="Smoke producer",
            description="Smoke producer metadata",
            engine="python",
            outputs=["video"],
            rules=["smoke producer rule"],
            prompts=[],
        )
        assert "smoke_check" in metadata.all_checks_metadata()
        assert "smoke_producer" in metadata.all_producers_metadata()
        _full_profile(data_dir, "dating/profile_1", audio=False)
        profile_id = profile_db_id(data_dir, "dating/profile_1")
        seed_check(
            data_dir,
            profile_id,
            check_id="smoke_check",
            kind="clef",
            stage="source",
            position=0,
            name="Smoke check",
            description="Smoke QA check metadata",
            model="smoke-model",
            reasoning_effort=None,
            prompt="Проверь кадры.",
            thresholds={"smoke": 1.0},
            frames=3,
            pass_score=None,
        )

        response = _get(_client(), f"{_PREFIX}/profile_1")

        assert response.status_code == 200
        body = response.json()
        generation = _stage(body["stages"], "generation")
        assert [check["id"] for check in generation["checks"]] == ["smoke_check"]
        smoke = generation["checks"][0]
        assert smoke["name"] == "Smoke check"
        assert smoke["description"] == "Smoke QA check metadata"
        assert smoke["stage"] == "source"
        assert smoke["flow"] == generation["flow"]
        assert smoke["schedule"] == generation["schedule"]
        assert smoke["mode"] == generation["mode"]
        overview = _get(_client(), f"{_SETTINGS_PREFIX}/readonly").json()
        assert "smoke_producer" in overview["producers"]
        assert "smoke_check" in overview["checks"]
    finally:
        production_qa.reset()
        producer_registry.reset()


def test_readonly_settings_api_returns_safe_values_and_hides_secrets(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CONTENT_FACTORY_DEVICE_GATE_ENABLED", "true")
    monkeypatch.setenv("CONTENT_FACTORY_DELIVERY_RETENTION_HOURS", "24")
    monkeypatch.setenv("GENERATOR_RENT_POOL_SIZE", "1")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-secret-value")
    monkeypatch.setenv("VAST_API_TOKEN", "vast-secret-value")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "telegram-secret-value")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "telegram-chat-value")
    monkeypatch.setenv(
        "CONTENT_FACTORY_DATABASE_URL",
        "postgresql://user:database-secret-value@127.0.0.1:1/content_factory",
    )
    monkeypatch.setattr(settings_overview, "db_exists", lambda path: False)
    client = _client()

    response = _get(client, f"{_SETTINGS_PREFIX}/readonly")
    alias = _get(client, f"{_SETTINGS_PREFIX}/overview")

    assert response.status_code == 200
    assert alias.status_code == 200
    body = response.json()
    assert body == alias.json()
    assert body["run"]["batch"] == 20
    assert body["run"]["interval"] == "15m"
    assert body["session"] == {"queries": 3, "duration": "5m"}
    assert body["generator"]["target"] == 20
    assert body["generator"]["refill_at"] == 2
    assert body["languages"]["ru"]["stock_target"] == 150
    assert body["delivery"]["max_count"] == 100
    assert body["env"]["CONTENT_FACTORY_DELIVERY_RETENTION_HOURS"] == 24
    assert body["device"]["link_ttl_hours"] == 24
    assert body["device"]["ttl_days"] == 180
    assert body["device"]["gate_enabled"] is True
    assert body["env"]["GENERATOR_RENT_POOL_SIZE"] == 1
    assert body["safety"]["frames"] == 12
    assert body["safety"]["threshold"] == 0.5
    assert body["safety"]["nude_threshold"] == 0.3
    assert body["safety"]["frame_attempts"] == 2
    assert body["safety"]["job_timeout_seconds"] == 1800
    assert body["safety"]["health_timeout_seconds"] == 300
    assert body["steps"]["generation"]["mode"] == "manual"
    assert body["steps"]["generation"]["target"] == 20
    assert body["steps"]["generation"]["refill_at"] == 2
    assert body["steps"]["generation"]["limit"] == 1
    assert body["steps"]["text"]["mode"] == "auto"
    assert body["steps"]["text"]["limit"] == 5
    assert body["steps"]["assembly"]["mode"] == "auto"
    assert body["steps"]["assembly"]["limit"] == 5
    assert body["steps"]["uniq_qc"]["mode"] == "manual"
    assert body["steps"]["generation"]["guard"] == {
        "max_errors": 3,
        "max_idle_ticks": 6,
    }
    assert body["schedules"]["profile_refill"]["schedule"] == "*/15 * * * *"
    assert body["schedules"]["titles"]["schedule"] == "*/10 * * * *"
    assert body["schedules"]["generate_batch"]["schedule"] == "manual"
    checks = body["checks"]
    for check_id in ("clef", "jade", "check_video", "check_image", "uniq_qc", "titles"):
        assert check_id in checks
    producers = body["producers"]
    for producer_id in ("vast", "script", "card", "uniq"):
        assert producer_id in producers
    assert "clef" in {check["id"] for stage in body["stages"] for check in stage["checks"]}

    text = response.text
    for secret in (
        _TOKEN,
        "openai-secret-value",
        "vast-secret-value",
        "telegram-secret-value",
        "telegram-chat-value",
        "database-secret-value",
    ):
        assert secret not in text
    for key in (
        "VAST_API_TOKEN",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "CONTENT_FACTORY_DELIVERY_TOKEN",
        "CONTENT_FACTORY_DATABASE_URL",
    ):
        assert key not in text
    groups = {group["key"]: group for group in body["groups"]}
    assert [group["key"] for group in body["groups"]] == [
        "production",
        "delivery_access",
        "generator_qa",
        "steps_guard",
        "prefect",
        "secrets_llm",
    ]
    secrets_rows = {row["key"]: row["value"] for row in groups["secrets_llm"]["rows"]}
    assert secrets_rows["OPENAI_API_KEY"] == "скрыт"
    assert secrets_rows["OPENAI_BASE_URL"] == "https://ollama.com/v1"


def test_readonly_settings_api_requires_token(data_dir: Path) -> None:
    client = _client()

    assert _get(client, f"{_SETTINGS_PREFIX}/readonly", token=None).status_code == 401


def test_readonly_settings_api_reports_unknown_prefect_and_bad_env(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CONTENT_FACTORY_PREFECT_CONFIG", str(data_dir / "missing.yaml"))
    client = _client()

    response = _get(client, f"{_SETTINGS_PREFIX}/readonly")

    assert response.status_code == 200
    body = response.json()
    assert body["prefect"]["available"] is False
    assert body["prefect"]["status"] == "unknown"
    assert body["schedules"] == {}

    monkeypatch.setenv("GENERATOR_RENT_POOL_SIZE", "not-a-number")
    broken = _get(_client(), f"{_SETTINGS_PREFIX}/readonly")

    assert broken.status_code == 500
    assert broken.json() == {"detail": "settings unavailable"}
    assert "not-a-number" not in broken.text


def test_readonly_settings_api_does_not_write_to_a_fresh_data_dir(data_dir: Path) -> None:
    response = _get(_client(), f"{_SETTINGS_PREFIX}/readonly")

    assert response.status_code == 200
    assert not data_dir.exists() or list(data_dir.iterdir()) == []


def test_readonly_settings_api_masks_secret_names_in_metadata(
    data_dir: Path,
) -> None:
    response = _get(_client(), f"{_SETTINGS_PREFIX}/readonly")

    assert response.status_code == 200
    body = response.json()
    payload = json.dumps(body, ensure_ascii=False)
    for name in (
        "vast_api_token",
        "telegram_bot_token",
        "delivery_token",
    ):
        assert name not in payload.lower()
    groups = {group["key"]: group for group in body["groups"]}
    secrets_rows = {row["key"]: row for row in groups["secrets_llm"]["rows"]}
    key_row = secrets_rows["OPENAI_API_KEY"]
    assert key_row["value"] == "не задан"
    assert key_row["src"] == "env"


def _frontend_profile_url(profile_id: str) -> str:
    """Mirror frontend profileUrl in frontend/src/profiles.ts."""
    slash = profile_id.find("/")
    category = profile_id if slash < 0 else profile_id[:slash]
    name = "" if slash < 0 else profile_id[slash + 1 :]
    return f"{_PREFIX}/{quote(category, safe='')}/{quote(name, safe='')}"


def _frontend_production_url(profile_id: str) -> str:
    """Mirror frontend profileProductionUrl in frontend/src/profiles.ts."""
    slash = profile_id.find("/")
    category = profile_id if slash < 0 else profile_id[:slash]
    name = "" if slash < 0 else profile_id[slash + 1 :]
    return f"/api/v1/production/profiles/{quote(category, safe='')}/{quote(name, safe='')}"


def _frontend_normalize_pipeline(value: Any) -> list[str]:
    """Mirror frontend normalizePipeline accepting only block strings."""
    allowed = ("generation", "uniq", "qc", "text", "assembly")
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and item in allowed]


def test_detail_pipeline_stays_compatible_with_current_frontend(data_dir: Path) -> None:
    _full_profile(data_dir, "dating/profile_1")

    response = _get(_client(), f"{_PREFIX}/profile_1")

    assert response.status_code == 200
    body = response.json()
    assert _frontend_normalize_pipeline(body["pipeline"]) == [
        "generation",
        "text",
        "assembly",
    ]
    assert "text" in _frontend_normalize_pipeline(body["pipeline"])
    assert body["pipeline_blocks"] == body["pipeline"]
    assert [stage["id"] for stage in body["stages"]] == body["pipeline"]
    assert body["pipeline_stages"] == body["stages"]


def test_current_frontend_profile_urls_work_without_redirects(data_dir: Path) -> None:
    _full_profile(data_dir, "dating/profile_1")
    client = _client()
    base = _frontend_profile_url("profile_1")
    assert base == f"{_PREFIX}/profile_1/"
    detail = client.get(base, headers=_headers(), follow_redirects=False)
    assert detail.status_code == 200
    assert detail.json()["id"] == "profile_1"

    prompts_url = f"{base}/prompts"
    assert prompts_url == f"{_PREFIX}/profile_1//prompts"
    prompts = client.get(prompts_url, headers=_headers(), follow_redirects=False)
    assert prompts.status_code == 200
    template = client.put(
        f"{base}/prompts/template",
        json={"text": "new scene template"},
        headers=_headers(),
        follow_redirects=False,
    )
    assert template.status_code == 200
    card = client.put(
        f"{base}/prompts/cards/c01",
        json={"text": "new card prompt"},
        headers=_headers(),
        follow_redirects=False,
    )
    assert card.status_code == 200
    assert card.json()["overridden"] is True
    text = client.put(
        f"{base}/prompts/text",
        json={"text": "new text prompt"},
        headers=_headers(),
        follow_redirects=False,
    )
    assert text.status_code == 200
    updated = client.get(prompts_url, headers=_headers(), follow_redirects=False).json()
    assert updated["template"]["text"] == "new scene template"
    assert updated["photo"]["text"] == "new text prompt"
    assert updated["cards"][0]["overridden"] is True

    production = _frontend_production_url("profile_1")
    assert production == "/api/v1/production/profiles/profile_1/"
    mode = client.put(
        f"{production}/mode",
        json={"mode": "manual"},
        headers=_headers(),
        follow_redirects=False,
    )
    assert mode.status_code == 200
    reset = client.post(
        f"{production}/reset",
        headers=_headers(),
        follow_redirects=False,
    )
    assert reset.status_code == 200

    legacy = _frontend_profile_url("dating/profile_1")
    assert client.get(legacy, headers=_headers(), follow_redirects=False).status_code == 200
    assert (
        client.get(f"{legacy}/prompts", headers=_headers(), follow_redirects=False).status_code
        == 200
    )
    legacy_production = _frontend_production_url("dating/profile_1")
    assert (
        client.put(
            f"{legacy_production}/mode",
            json={"mode": "manual"},
            headers=_headers(),
            follow_redirects=False,
        ).status_code
        == 200
    )


def test_recipe_variants_are_exposed_without_legacy_production(data_dir: Path) -> None:
    _full_profile(data_dir, "dating/profile_1")

    response = _get(_client(), f"{_PREFIX}/profile_1")

    assert response.status_code == 200
    body = response.json()
    assert body["production"] == []
    recipe = body["recipe"]
    assert [variant["id"] for variant in recipe["variants"]] == ["main"]
    assert [(step["id"], step["cube"]) for step in recipe["variants"][0]["steps"]] == [
        ("llm_step", "llm")
    ]
    generation = _stage(body["stages"], "generation")
    assert generation["producer"] is None
    assert generation["producers"] == []
    assert generation["producer_metadata"] is None


def test_detail_reads_profile_checks_from_database_with_reasoning_effort(
    data_dir: Path,
) -> None:
    _full_profile(data_dir)
    profile_id = profile_db_id(data_dir, "dating/profile_1")
    seed_check(
        data_dir,
        profile_id,
        check_id="jade",
        stage="text",
        position=0,
        name="Jade DB",
        description="Jade из БД",
        model="judge-db",
        reasoning_effort="high",
        prompt="РУБРИКА JADE ИЗ БД",
        criteria=("clarity",),
        floors={"clarity": 6},
        pass_score=85,
    )
    seed_check(
        data_dir,
        profile_id,
        check_id="logic",
        stage="text",
        position=1,
        name="Логика",
        description="Проверка логики из БД",
        model="logic-model",
        reasoning_effort="low",
        prompt="Промпт логики из БД",
        criteria=("clarity",),
        floors={"clarity": 5},
        pass_score=75,
    )
    seed_check(
        data_dir,
        profile_id,
        check_id="disabled_db",
        stage="text",
        position=2,
        enabled=False,
        reasoning_effort=None,
        prompt="Выключенная проверка из БД",
    )
    seed_check(
        data_dir,
        profile_id,
        check_id="broken_effort",
        stage="text",
        position=3,
        reasoning_effort="high",
        prompt="Проверка с битым reasoning_effort",
    )
    set_raw_reasoning_effort(data_dir, profile_id, "broken_effort", "extreme")
    client = _client()

    response = _get(client, f"{_PREFIX}/dating/profile_1")
    canonical = _get(client, f"{_PREFIX}/profile_1")
    prompts = _get(client, f"{_PREFIX}/profile_1/prompts")

    assert response.status_code == 200
    assert canonical.status_code == 200
    assert canonical.json() == response.json()
    body = canonical.json()
    text = _stage(body["stages"], "text")
    assert [check["id"] for check in text["checks"]] == [
        "jade",
        "logic",
        "disabled_db",
        "broken_effort",
    ]
    checks = {check["id"]: check for check in text["checks"]}
    assert checks["jade"]["prompt"] == "РУБРИКА JADE ИЗ БД"
    assert checks["jade"]["model"] == "judge-db"
    assert checks["jade"]["reasoning_effort"] == "high"
    assert checks["jade"]["criteria"] == ["clarity"]
    assert checks["jade"]["floors"] == {"clarity": 6}
    assert checks["jade"]["pass_score"] == 85
    assert checks["logic"]["reasoning_effort"] == "low"
    assert checks["logic"]["prompt"] == "Промпт логики из БД"
    assert checks["disabled_db"]["enabled"] is False
    assert checks["broken_effort"]["reasoning_effort"] == "extreme"
    assert "profile.yaml#checks.jade.prompt" in checks["jade"]["prompt_links"]
    prompt_body = prompts.json()
    assert prompt_body["roles"]["qa"]["cards"][0]["body"] == "РУБРИКА JADE ИЗ БД"


def test_profile_without_db_checks_ignores_yaml_and_returns_recipe_checks(
    data_dir: Path,
) -> None:
    _full_profile(
        data_dir,
        "dating/profile_1",
        checks=[
            {
                "id": "yaml_only",
                "kind": "llm",
                "stage": "text",
                "prompt": "YAML ONLY",
                "criteria": ["clarity"],
            }
        ],
    )
    client = _client()

    detail = _get(client, f"{_PREFIX}/profile_1")
    prompts = _get(client, f"{_PREFIX}/profile_1/prompts")

    assert detail.status_code == 200 and prompts.status_code == 200
    body = detail.json()
    assert [check["id"] for check in body["recipe"]["checks"]] == ["yaml_only"]
    text = _stage(body["stages"], "text")
    assert text["checks"] == []
    prompt_body = prompts.json()
    assert prompt_body["checks"] == []
    assert prompt_body["roles"]["qa"]["count"] == 0
    assert prompt_body["roles"]["qa"]["rotation"] == "none"
    assert prompt_body["roles"]["qa"]["next"] is None
    assert prompt_body["roles"]["qa"]["message"]
    assert prompt_body["topics"] == []
    assert prompt_body["text_settings"] == {
        "writer_model": None,
        "writer_reasoning_effort": None,
        "topic_window": 50,
        "title_window": 50,
    }


def test_text_stage_without_db_checks_has_no_file_jade_check(data_dir: Path) -> None:
    _full_profile(
        data_dir,
        "dating/profile_1",
        extra={
            "checks": [
                {
                    "id": "jade",
                    "kind": "llm",
                    "stage": "text",
                    "prompt": "YAML JADE",
                    "criteria": ("hook",),
                }
            ]
        },
    )
    client = _client()

    detail = _get(client, f"{_PREFIX}/profile_1")
    prompts = _get(client, f"{_PREFIX}/profile_1/prompts")

    assert detail.status_code == 200 and prompts.status_code == 200
    text = _stage(detail.json()["stages"], "text")
    assert text["checks"] == []
    assert prompts.json()["checks"] == []


def test_create_profile_accepts_checks_and_rejects_engine_keys_in_checks(
    data_dir: Path,
) -> None:
    from tests.unit.common.profile_helpers import seed_catalog

    seed_catalog(data_dir, themes=("psychology",), languages=("ru",))
    payload: dict[str, Any] = {
        "profile_id": "psychology/profile_new",
        "profile_type": "shorts",
        "method": "generation",
        "pipeline": ["generation", "text", "assembly"],
        "language": "ru",
        "theme": "psychology",
        "recipe": {
            "variants": {
                "main": {
                    "type": "video",
                    "steps": [{"id": "llm_step", "cube": "llm"}],
                }
            }
        },
        "checks": [
            {
                "id": "clef_profile",
                "kind": "clef",
                "stage": "source",
                "questions": {"glitch": "видны артефакты"},
                "thresholds": {"glitch": 0.4},
            }
        ],
    }
    client = _client()

    created = client.post(_PREFIX, json=payload, headers=_headers())
    assert created.status_code == 201, created.text
    loaded = load_profile("psychology/profile_new", data_dir / PROFILES_DIR)
    assert [check.id for check in loaded.checks] == ["clef_profile"]
    detail = _get(client, f"{_PREFIX}/profile_1")
    assert [check["id"] for check in detail.json()["recipe"]["checks"]] == ["clef_profile"]
    generation = _stage(detail.json()["stages"], "generation")
    assert generation["checks"] == []

    bad = dict(payload, profile_id="psychology/profile_bad")
    bad["checks"] = [
        {
            "id": "clef_profile",
            "kind": "clef",
            "stage": "source",
            "params": {"seed": 42},
        }
    ]
    rejected = client.post(_PREFIX, json=bad, headers=_headers())
    assert rejected.status_code == 422

    bad_stage = dict(payload, profile_id="psychology/profile_bad_stage")
    bad_stage["checks"] = [
        {
            "id": "clef_profile",
            "kind": "clef",
            "stage": "unknown",
            "questions": {"glitch": "видны артефакты"},
        }
    ]
    rejected_stage = client.post(_PREFIX, json=bad_stage, headers=_headers())
    assert rejected_stage.status_code == 422


def test_create_profile_checks_resolve_files_written_by_request(data_dir: Path) -> None:
    from tests.unit.common.profile_helpers import seed_catalog

    seed_catalog(data_dir, themes=("posts",), languages=("ru",))
    fonts = data_dir / PROFILES_DIR / "_shared" / "fonts"
    fonts.mkdir(parents=True, exist_ok=True)
    (fonts / "arialbd.ttf").write_bytes(b"font")
    payload: dict[str, Any] = {
        "profile_id": "posts/profile_files",
        "profile_type": "posts",
        "method": "programmatic",
        "pipeline": ["generation", "text", "assembly"],
        "language": "ru",
        "theme": "posts",
        "width": 1080,
        "height": 1350,
        "font": "arialbd.ttf",
        "text_prompt": "Сгенерируй текст поста.",
        "recipe": {
            "variants": {
                "main": {
                    "type": "photo",
                    "steps": [{"id": "llm_step", "cube": "llm"}],
                }
            }
        },
        "checks": [
            {
                "id": "judge_file",
                "kind": "llm",
                "stage": "assembly",
                "prompt": "text_prompt.txt",
                "rubric": "text_prompt.txt",
                "criteria": ["clarity"],
                "pass_score": 70,
            }
        ],
    }
    client = _client()

    created = client.post(_PREFIX, json=payload, headers=_headers())
    assert created.status_code == 201, created.text
    loaded = load_profile("posts/profile_files", data_dir / PROFILES_DIR)
    judge = next(check for check in loaded.checks if check.id == "judge_file")
    assert judge.prompt == "Сгенерируй текст поста."
    assert judge.rubric == "Сгенерируй текст поста."
    assert "text_prompt.txt" in judge.prompt_links
    detail = _get(client, f"{_PREFIX}/{created.json()['id']}")
    assert detail.status_code == 200
    assembly = _stage(detail.json()["stages"], "assembly")
    assert all(check["id"] != "judge_file" for check in assembly["checks"])

    missing = dict(
        payload,
        profile_id="posts/profile_missing",
        checks=[
            {
                "id": "judge_missing",
                "kind": "llm",
                "stage": "assembly",
                "rubric": "missing_rubric.md",
                "criteria": ["clarity"],
                "pass_score": 70,
            }
        ],
    )
    rejected = client.post(_PREFIX, json=missing, headers=_headers())
    assert rejected.status_code == 422


def test_profile_check_secrets_in_params_thresholds_and_model_are_rejected(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit.common.profile_helpers import seed_catalog

    secret = "sk-api-param-secret"
    monkeypatch.setenv("OPENAI_API_KEY", secret)
    seed_catalog(data_dir, themes=("psychology",), languages=("ru",))
    base: dict[str, Any] = {
        "profile_type": "shorts",
        "method": "generation",
        "pipeline": ["generation", "text", "assembly"],
        "language": "ru",
        "theme": "psychology",
        "recipe": {
            "variants": {
                "main": {
                    "type": "video",
                    "steps": [{"id": "llm_step", "cube": "llm"}],
                }
            }
        },
    }
    cases: tuple[dict[str, Any], ...] = (
        {"params": {"meta": {"token": secret}}},
        {"params": {secret: "value"}},
        {"thresholds": {secret: 0.4}},
        {"model": secret},
        {"params": {"model": secret}},
    )
    client = _client()

    for index, fields in enumerate(cases):
        profile_id = f"psychology/profile_secret_{index}"
        payload = dict(
            base,
            profile_id=profile_id,
            checks=[{"id": "clef_profile", "kind": "clef", "stage": "source"} | fields],
        )
        response = client.post(_PREFIX, json=payload, headers=_headers())

        assert response.status_code == 422
        assert secret not in response.text
        detail = _get(client, f"{_PREFIX}/psychology/profile_secret_{index}")
        assert detail.status_code == 404
        assert secret not in detail.text


def test_profile_check_secrets_in_fields_and_path_like_texts_do_not_leak(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    log_records: list[dict[str, Any]],
) -> None:
    from tests.unit.common.profile_helpers import seed_catalog

    secret = "sk-field-secret-123"
    monkeypatch.setenv("OPENAI_API_KEY", secret)
    seed_catalog(data_dir, themes=("psychology",), languages=("ru",))
    base: dict[str, Any] = {
        "profile_type": "shorts",
        "method": "generation",
        "pipeline": ["generation", "text", "assembly"],
        "language": "ru",
        "theme": "psychology",
        "recipe": {
            "variants": {
                "main": {
                    "type": "video",
                    "steps": [{"id": "llm_step", "cube": "llm"}],
                }
            }
        },
    }
    cases: tuple[dict[str, Any], ...] = (
        {"rubric": f"/v1 {secret}"},
        {"prompt": f"{secret}.txt"},
        {"floors": {secret: 5}},
        {secret: "value"},
        {"id": secret},
        {"kind": secret},
        {"stage": secret},
    )
    client = _client()

    for index, fields in enumerate(cases):
        check = {"id": "clef_profile", "kind": "clef", "stage": "source"} | fields
        payload = dict(base, profile_id=f"psychology/profile_leak_{index}", checks=[check])
        response = client.post(_PREFIX, json=payload, headers=_headers())

        assert response.status_code == 422
        assert secret not in response.text
        detail = _get(client, f"{_PREFIX}/psychology/profile_leak_{index}")
        assert detail.status_code == 404
        assert secret not in detail.text
    logged = "\n".join(
        f"{record['message']} {record.get('extra')!r} {record.get('exception')!r}"
        for record in log_records
    )
    assert secret not in logged
