"""Single entry of the supplier capsule: four independent scenarios.

Each scenario is one tick of its own Prefect flow. They never call each other:
the collector stores found cards, the filter checks metadata, the download
takes approved rows and the query step plans cycles. The queue, the run
journal and ``flow_state`` are the only handover between the ticks.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from content_factory.config.settings import (
    ClassifierSettings,
    QueryGeneratorSettings,
    Settings,
    SupplierSettings,
)
from content_factory.schemas.config.runtime import RuntimeConfig
from content_factory.schemas.supplier.collect import CollectResult
from content_factory.schemas.supplier.ports import ProbeFn
from content_factory.schemas.supplier.results import BatchReport
from content_factory.schemas.supplier.tick import QueriesTickResult
from content_factory.services.supplier.collect import collect_window as _collect_window
from content_factory.services.supplier.download_batch import download_batch as _download_batch
from content_factory.services.supplier.filter_batch import filter_batch as _filter_batch
from content_factory.services.supplier.queries_tick import run_queries_tick as _run_queries


def collect_window(
    *,
    runtime: RuntimeConfig,
    settings: Settings,
    supplier_settings: SupplierSettings,
    now: datetime | None = None,
) -> CollectResult:
    """Run one short browser window that only searches and stores cards.

    Args:
        runtime: Runtime limits from ``app_data/config/config.yaml``.
        settings: Service settings with the data root.
        supplier_settings: Supplier environment and profile settings.
        now: Current aware UTC moment; ``datetime.now(UTC)`` without it.

    Returns:
        Window outcome and query counters.

    Raises:
        SupplierError: The profile id is missing or the cycle journal cannot
            be read or written.
    """
    return _collect_window(
        runtime=runtime,
        settings=settings,
        supplier_settings=supplier_settings,
        now=now,
    )


def filter_batch(
    *,
    data_dir: Path,
    runtime: RuntimeConfig,
    supplier_settings: SupplierSettings,
    now: datetime,
    owner: str,
    probe: ProbeFn | None = None,
    deadline: float | None = None,
) -> BatchReport:
    """Check one batch of found videos and return the tick counters.

    Args:
        data_dir: Root ``app_data`` directory.
        runtime: Runtime limits, including the filter batch and tick duration.
        supplier_settings: Supplier environment settings for the metadata HTTP
            probe and the per-language config.
        now: Current aware UTC time used by the lease.
        owner: Identifier of this tick; only its own rows are released.
        probe: Optional metadata loader, in tests; ``None`` uses HTTP.
        deadline: Monotonic deadline; ``None`` starts one from now.

    Returns:
        Counters of taken, produced, skipped and failed rows.
    """
    return _filter_batch(
        data_dir=data_dir,
        runtime=runtime,
        supplier_settings=supplier_settings,
        now=now,
        owner=owner,
        probe=probe,
        deadline=deadline,
    )


def download_batch(
    *,
    data_dir: Path,
    runtime: RuntimeConfig,
    supplier_settings: SupplierSettings,
    now: datetime,
    owner: str,
    classifier_settings: ClassifierSettings | None = None,
    deadline: float | None = None,
) -> BatchReport:
    """Download one batch of approved videos and return the tick counters.

    Args:
        data_dir: Root ``app_data`` directory.
        runtime: Runtime limits, including the download batch and tick
            duration.
        supplier_settings: Supplier environment settings for the per-language
            config.
        now: Current aware UTC time used by the lease.
        owner: Identifier of this tick; only its own rows are released.
        classifier_settings: Text and frame classifier settings; ``None``
            reads the environment.
        deadline: Monotonic deadline; ``None`` starts one from now.

    Returns:
        Counters of taken, produced, skipped and failed rows.
    """
    return _download_batch(
        data_dir=data_dir,
        runtime=runtime,
        supplier_settings=supplier_settings,
        now=now,
        owner=owner,
        classifier_settings=classifier_settings,
        deadline=deadline,
    )


def run_queries(
    *,
    runtime: RuntimeConfig,
    settings: Settings,
    query_settings: QueryGeneratorSettings,
    now: datetime | None = None,
) -> QueriesTickResult:
    """Run one query planning tick: close cycles and open the next one.

    Args:
        runtime: Runtime limits from ``app_data/config/config.yaml``.
        settings: Service settings with the data root and the alert chat.
        query_settings: Query generator settings from the ``QUERIES_*``
            environment variables.
        now: Current aware UTC moment; ``datetime.now(UTC)`` without it.

    Returns:
        Outcome code, opened cycle and the model analysis, if any.

    Raises:
        SupplierError: The cycle journal cannot be read or written.
        LlmError: The model is unavailable; the current cycle is untouched and
            the next tick retries.
    """
    return _run_queries(
        runtime=runtime,
        settings=settings,
        query_settings=query_settings,
        now=now,
    )


__all__ = ["collect_window", "download_batch", "filter_batch", "run_queries"]
