"""Production capsule door: QA checks and stage metadata."""

from content_factory.services.production import metadata
from content_factory.services.production.qa import QA_FINAL, QA_SOURCE, default_checks
from content_factory.services.production.qa import run as run_qa

__all__ = (
    "QA_FINAL",
    "QA_SOURCE",
    "default_checks",
    "metadata",
    "run_qa",
)
