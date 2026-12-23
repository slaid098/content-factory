"""Production capsule door: recipe, QA and reports."""

from content_factory.services.production import metadata
from content_factory.services.production.qa import QA_FINAL, QA_SOURCE, default_checks
from content_factory.services.production.qa import run as run_qa
from content_factory.services.production.recipe import (
    CARD_PRODUCER,
    SCRIPT_PRODUCER,
    VAST_PRODUCER,
    read_recipe,
)
from content_factory.services.production.reports import build_report

__all__ = (
    "CARD_PRODUCER", "QA_FINAL", "QA_SOURCE", "SCRIPT_PRODUCER", "VAST_PRODUCER", "build_report",
    "default_checks", "metadata", "read_recipe", "run_qa")  # fmt: skip
