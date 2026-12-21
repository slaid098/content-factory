"""Lazy entry points of the generator capsule used by generator cubes."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from content_factory.schemas.generator.journal import ServerJournal


def default_comfy_client(connection: Any) -> Any:
    """Build the production ComfyUI client of *connection*."""
    from content_factory.services.generator.service import build_comfy_client

    return build_comfy_client(connection)


def output_file(filename: str, subfolder: str, folder_type: str) -> Any:
    """Build the ComfyUI output reference of the generator capsule."""
    from content_factory.services.generator.service import make_output_file

    return make_output_file(filename, subfolder, folder_type)


def default_server_journal(data_dir: Path) -> ServerJournal:
    """Build the production server journal under *data_dir*."""
    from content_factory.services.generator.service import open_server_journal

    return cast("ServerJournal", open_server_journal(data_dir))


def default_vast_provider(token: str) -> Any:
    """Build the production Vast.ai provider for *token*."""
    from content_factory.services.generator.service import build_vast_provider

    return build_vast_provider(token)


def default_vast_session(
    profile: Any,
    settings: Any,
    *,
    provider: Any,
    journal: Any,
    run_id: str | None,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
    healthy: Callable[[Any], bool],
) -> Any:
    """Build the production rental session with injected ports."""
    from content_factory.services.generator.service import build_vast_session

    return build_vast_session(
        profile,
        settings,
        provider=provider,
        journal=journal,
        run_id=run_id,
        sleep=sleep,
        clock=clock,
        healthy=healthy,
    )


def vast_healthy(connection: Any) -> bool:
    """Check the default Vast.ai ComfyUI health endpoint."""
    from content_factory.services.generator.service import check_vast_health

    return check_vast_health(connection)


def destroy_verified(
    provider: Any,
    contract_id: str,
    *,
    sleep: Callable[[float], None],
) -> None:
    """Destroy one own server through the generator capsule entry."""
    from content_factory.services.generator.service import (
        destroy_verified as destroy,
    )

    destroy(provider, contract_id, sleep=sleep)


def connection_from_instance(contract_id: str, instance: Any) -> Any:
    """Build a server connection from one Vast.ai instance payload."""
    from content_factory.services.generator.service import parse_vast_connection

    return parse_vast_connection(contract_id, instance)


def is_permanent_vast_rent_error(error: Exception) -> bool:
    """Return whether *error* is an unrecoverable Vast.ai rental refusal."""
    from content_factory.services.generator.service import (
        is_permanent_vast_rent_error as check,
    )

    return check(error)


__all__ = [
    "connection_from_instance",
    "default_comfy_client",
    "default_server_journal",
    "default_vast_provider",
    "default_vast_session",
    "destroy_verified",
    "is_permanent_vast_rent_error",
    "output_file",
    "vast_healthy",
]
