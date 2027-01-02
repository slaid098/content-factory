"""Environment isolation for generator tests."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from content_factory.services.production import qa as production_qa
from content_factory.services.production import registry as producers

_ENV_NAMES = (
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "VAST_API_TOKEN",
    "GENERATOR_MODEL",
    "GENERATOR_JUDGE_MODEL",
    "GENERATOR_REASONING_EFFORT",
    "GENERATOR_JUDGE_REASONING_EFFORT",
    "GENERATOR_MAX_COST_PER_HOUR",
    "GENERATOR_MAX_INET_COST_PER_GB",
    "GENERATOR_INET_DOWN",
    "GENERATOR_IMAGE_GB",
    "GENERATOR_VIDEO_GB",
    "GENERATOR_AVG_VIDEO_MIN",
    "GENERATOR_OUTPUT_DIR",
    "GENERATOR_SERVER_READY_TIMEOUT",
    "GENERATOR_MAX_SERVERS",
    "GENERATOR_ITEMS_PER_SERVER",
    "GENERATOR_OFFER_REFRESH_SECONDS",
    "GENERATOR_COMFY_HEALTH_TIMEOUT",
    "GENERATOR_COLD_START_TIMEOUT",
    "GENERATOR_VIDEO_TIMEOUT",
    "GENERATOR_COMFY_HEALTH_INTERVAL",
    "GENERATOR_SAFETY_ENABLED",
    "GENERATOR_SAFETY_FRAMES",
    "GENERATOR_SAFETY_THRESHOLD",
    "GENERATOR_SAFETY_NUDE_THRESHOLD",
    "GENERATOR_SAFETY_FRAME_ATTEMPTS",
    "GENERATOR_CLEF_MODEL",
)


@pytest.fixture(autouse=True)
def _clean_generator_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Clear generator variables so the host environment cannot leak in."""
    for name in _ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    yield


@pytest.fixture(autouse=True)
def _clean_production_registries() -> Iterator[None]:
    """Drop producer and QA injections after every test."""
    producers.reset()
    production_qa.reset()
    yield
    producers.reset()
    production_qa.reset()
