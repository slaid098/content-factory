"""Production capsule door: the layered pipeline, its checks and reports."""

from content_factory.services.production import metadata
from content_factory.services.production.groups import group_profiles
from content_factory.services.production.pipeline import run_pipeline
from content_factory.services.production.qa import QA_FINAL, QA_SOURCE, default_checks
from content_factory.services.production.qa import run as run_qa
from content_factory.services.production.recipe import DEFAULT_RECIPE, filter_recipe, read_recipe
from content_factory.services.production.registry import (
    CARD_PRODUCER,
    SCRIPT_PRODUCER,
    VAST_PRODUCER,
    ProducerRegistry,
    card_producer,
    default_producers,
)
from content_factory.services.production.reports import build_report
from content_factory.services.production.uniq import UniqProducer
from content_factory.services.production.uniq_engine import is_incompatibility, preflight
from content_factory.services.production.uniq_shadow import UniqShadowProducer

__all__ = (
    "CARD_PRODUCER", "DEFAULT_RECIPE", "QA_FINAL", "QA_SOURCE", "SCRIPT_PRODUCER",
    "VAST_PRODUCER", "ProducerRegistry", "UniqProducer", "UniqShadowProducer",
    "build_report", "card_producer", "default_checks", "default_producers",
    "filter_recipe", "group_profiles", "is_incompatibility", "metadata",
    "preflight", "read_recipe", "run_pipeline", "run_qa",
)  # fmt: skip
