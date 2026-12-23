"""Production capsule door: recipe, QA and reports."""

from content_factory.services.production import metadata
from content_factory.services.production.qa import QA_FINAL, QA_SOURCE, default_checks
from content_factory.services.production.qa import run as run_qa
from content_factory.services.production.recipe import DEFAULT_RECIPE, filter_recipe, read_recipe
from content_factory.services.production.registry import ProducerRegistry
from content_factory.services.production.reports import build_report

__all__ = (
    "DEFAULT_RECIPE", "QA_FINAL", "QA_SOURCE", "ProducerRegistry", "build_report",
    "default_checks", "filter_recipe", "metadata", "read_recipe", "run_qa")  # fmt: skip
