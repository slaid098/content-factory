"""Adoption and ownership check of an existing own GPU server by a cube.

The server step rents or adopts a server for the batch; later steps of the
same item (``comfy``, ``download``) may run on a resume pass without the
server step. This helper checks that the persisted link still names an own
``content-factory-generator`` instance, probes health when requested and
registers the server in the per-pass tracker so ``finally`` tears it down.
Without a worker tracker the cube keeps its stateless contract.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any

from loguru import logger

from content_factory.config.settings import GeneratorSettings, load_generator_settings
from content_factory.exceptions.errors import ConfigError
from content_factory.schemas.cubes.contract import CubeContext
from content_factory.schemas.cubes.durable import AdoptResult
from content_factory.services.cubes import generator_ports
from content_factory.services.cubes import server as server_module
from content_factory.services.cubes._shared import (
    _ArtifactError,
    _ServerRef,
    nonblank_text,
    parse_server_ref,
    resolve_client,
)
from content_factory.services.cubes.ownership import (
    check_owner,
    fill_from_instance,
    lookup_gone,
)
from content_factory.services.cubes.state import (
    block_rent,
    mark_server_lost,
    record_server,
)

_ORIGINAL_PROVIDER = server_module.default_vast_provider
_ORIGINAL_JOURNAL = server_module.default_server_journal


def probe_ref_health(
    ref: _ServerRef,
    *,
    transport: Any,
    client: Any,
    client_factory: Callable[[Any], Any] | None,
) -> bool:
    """Check ``/system_stats`` of a persisted server link once."""
    try:
        connection = ref.connection()
    except _ArtifactError:
        return False
    active: Any = None
    owned = False
    try:
        active, owned = resolve_client(
            transport,
            client,
            client_factory,
            connection,
            marker="system_stats",
            default_factory=generator_ports.default_comfy_client,
        )
        stats = getattr(active, "system_stats", None)
        if not callable(stats):
            return True
        result = stats()
    except Exception:  # noqa: BLE001 — any health error fails the probe
        return False
    finally:
        if owned and active is not None:
            close = getattr(active, "close", None)
            if callable(close):
                with contextlib.suppress(Exception):
                    close()
    return result is not None and result is not False


def adopt_server(
    context: CubeContext,
    ref: _ServerRef,
    *,
    provider: Any = None,
    journal: Any = None,
    health: Callable[[_ServerRef], bool] | None = None,
    settings: GeneratorSettings | None = None,
    block_on_fail: bool = True,
) -> AdoptResult:
    """Verify an existing own server link and register it for teardown."""
    if context.servers is None:
        return AdoptResult("ok", link=_link_payload(ref))
    existing = _existing_adopt(context, ref)
    if existing is not None:
        return existing
    resolved_provider = provider or _provider_for(context, ref.contract_id, settings)
    resolved_journal = journal or _journal_for(context, ref.contract_id, resolved_provider)
    if resolved_provider is None:
        reason = f"нет провайдера Vast.ai для проверки владения сервером {ref.contract_id}"
        _log_fail(context, ref, "retry", reason, block_on_fail)
        return AdoptResult("retry", reason=reason, journal=resolved_journal)
    status, instance, reason = _check_owner(resolved_provider, ref)
    if status == "lost":
        return _lost(context, ref, resolved_journal, reason, resolved_provider, block_on_fail)
    if status != "ok":
        mapped = "failed" if status in {"foreign", "permanent"} else "retry"
        _log_fail(context, ref, mapped, reason, block_on_fail)
        return AdoptResult(
            mapped,
            reason=reason,
            provider=resolved_provider,
            journal=resolved_journal,
        )
    filled, server_id, link = _prepared_link(ref, instance, resolved_journal)
    if health is not None and not _healthy(health, filled):
        return _unhealthy(
            context,
            filled,
            resolved_provider,
            resolved_journal,
            server_id,
            link,
            block_on_fail,
        )
    return _accepted(context, filled, resolved_provider, resolved_journal, server_id, link)


def _existing_adopt(context: CubeContext, ref: _ServerRef) -> AdoptResult | None:
    """Return the already validated tracked result of *ref*, when present."""
    existing = _tracked(context, ref.contract_id)
    if existing is None or not getattr(existing, "validated", False):
        return None
    link = dict(getattr(existing, "link", {}) or {})
    return AdoptResult(
        "ok",
        link=link or _link_payload(ref),
        provider=getattr(existing, "provider", None),
        journal=getattr(existing, "journal", None),
        server_id=getattr(existing, "server_id", None),
    )


def _prepared_link(
    ref: _ServerRef,
    instance: Mapping[str, Any] | None,
    journal: Any,
) -> tuple[_ServerRef, str | None, dict[str, Any]]:
    """Build the confirmed server link and its journal row id."""
    filled = ref if instance is None else _fill_link(ref, instance)
    link = _link_payload(filled)
    server_id = (
        filled.server_id
        or nonblank_text(link.get("server_id"))
        or _journal_row_id(journal, filled.contract_id)
    )
    if server_id:
        link["server_id"] = server_id
    return filled, server_id, link


def _unhealthy(
    context: CubeContext,
    filled: _ServerRef,
    provider: Any,
    journal: Any,
    server_id: str | None,
    link: dict[str, Any],
    block_on_fail: bool,
) -> AdoptResult:
    """Handle a server that exists but failed its health probe."""
    reason = f"сервер {filled.contract_id} не отвечает на system_stats"
    if provider is not None and _lookup_gone(provider, filled.contract_id):
        return _lost(
            context,
            filled,
            journal,
            reason,
            provider,
            block_on_fail,
            server_id=server_id,
        )
    if block_on_fail:
        block_rent(context)
    record_server(
        context,
        filled,
        provider=provider,
        journal=journal,
        adopted=True,
        server_id=server_id,
        link=link,
        primary=False,
        validated=False,
        retain=False,
    )
    return AdoptResult(
        "retry",
        reason=reason,
        provider=provider,
        journal=journal,
        server_id=server_id,
        link=link,
    )


def _accepted(
    context: CubeContext,
    filled: _ServerRef,
    provider: Any,
    journal: Any,
    server_id: str | None,
    link: dict[str, Any],
) -> AdoptResult:
    """Register a healthy own server in the pass tracker."""
    record_server(
        context,
        filled,
        provider=provider,
        journal=journal,
        adopted=True,
        server_id=server_id,
        link=link,
    )
    _journal_ready(journal, server_id, filled)
    return AdoptResult(
        "ok",
        link=link,
        provider=provider,
        journal=journal,
        server_id=server_id,
    )


def _lost(
    context: CubeContext,
    ref: _ServerRef,
    journal: Any,
    reason: str,
    provider: Any,
    block_on_fail: bool,
    *,
    server_id: str | None = None,
) -> AdoptResult:
    """Mark an own vanished server lost and forbid a new rental this pass."""
    _mark_journal_lost(journal, ref.contract_id, reason)
    mark_server_lost(context, ref.contract_id, reason)
    if block_on_fail:
        block_rent(context)
    logger.bind(contract_id=ref.contract_id, status="lost", error=reason).warning(
        "Сервер {} потерян: {}", ref.contract_id, reason
    )
    return AdoptResult(
        "lost",
        reason=reason,
        provider=provider,
        journal=journal,
        server_id=server_id or ref.server_id,
    )


def _log_fail(context: CubeContext, ref: _ServerRef, status: str, reason: str, block: bool) -> None:
    """Block new rents on an unusable own server and log the outcome."""
    if block:
        block_rent(context)
    logger.bind(contract_id=ref.contract_id, status=status, error=reason).warning(
        "Сервер {} не принят для работы: {}",
        ref.contract_id,
        reason,
    )


def _healthy(health: Callable[[_ServerRef], bool], ref: _ServerRef) -> bool:
    """Run one health probe without letting its exception escape."""
    try:
        return bool(health(ref))
    except Exception:  # noqa: BLE001 — any health failure is a failed probe
        return False


def _tracked(context: CubeContext, contract_id: str) -> Any:
    """Return the tracked entry of *contract_id* when the tracker exposes it."""
    method = getattr(context.servers, "_tracked", None)
    if not callable(method):
        return None
    try:
        return method(contract_id)
    except Exception:  # noqa: BLE001 — broken tracker behaves as untracked
        return None


def _provider_for(
    context: CubeContext,
    contract_id: str,
    settings: GeneratorSettings | None,
) -> Any:
    """Resolve a provider from the tracker, explicit settings or the token."""
    tracker = context.servers
    method = getattr(tracker, "provider_for", None)
    if callable(method):
        try:
            value = method(contract_id)
        except Exception:  # noqa: BLE001 — tracker lookup is best effort
            value = None
        if value is not None:
            return value
    del contract_id
    return resolve_default_provider(settings)


def _provider_factory() -> Callable[[str], Any]:
    """Return the current default provider factory, honouring test patches."""
    if server_module.default_vast_provider is not _ORIGINAL_PROVIDER:
        return server_module.default_vast_provider
    return generator_ports.default_vast_provider


def resolve_default_provider(settings: GeneratorSettings | None = None) -> Any:
    """Build the default Vast.ai provider from settings or the environment."""
    try:
        current = settings if settings is not None else load_generator_settings()
    except ConfigError:
        return None
    token = ""
    if current.vast_api_token is not None:
        token = current.vast_api_token.get_secret_value().strip()
    if not token:
        return None
    factory = _provider_factory()
    try:
        return factory(token)
    except Exception as ex:  # noqa: BLE001 — unavailable provider leaves caller to decide
        logger.bind(error=str(ex), error_type=type(ex).__name__).warning(
            "Не удалось создать провайдера Vast.ai: {}",
            ex,
        )
        return None


def resolve_default_journal(data_dir: Any) -> Any:
    """Open the default server journal under *data_dir*, when possible."""
    factory = _journal_factory()
    try:
        return factory(data_dir)
    except Exception as ex:  # noqa: BLE001 — journal absence is not fatal for use
        logger.bind(error=str(ex), error_type=type(ex).__name__).warning(
            "Не удалось открыть журнал серверов: {}",
            ex,
        )
        return None


def _journal_for(context: CubeContext, contract_id: str, provider: Any) -> Any:
    """Resolve the server journal from the tracker or the data directory."""
    tracker = context.servers
    method = getattr(tracker, "journal_for", None)
    if callable(method):
        try:
            value = method(contract_id)
        except Exception:  # noqa: BLE001 — tracker lookup is best effort
            value = None
        if value is not None:
            return value
    if provider is None:
        return None
    factory = _journal_factory()
    try:
        return factory(context.data_dir)
    except Exception as ex:  # noqa: BLE001 — journal absence is not fatal for use
        logger.bind(error=str(ex), error_type=type(ex).__name__).warning(
            "Не удалось открыть журнал серверов для {}",
            contract_id,
        )
        return None


def _journal_factory() -> Callable[[Any], Any]:
    """Return the current default journal factory, honouring test patches."""
    if server_module.default_server_journal is not _ORIGINAL_JOURNAL:
        return server_module.default_server_journal
    return generator_ports.default_server_journal


def _check_owner(
    provider: Any,
    ref: _ServerRef,
) -> tuple[str, Mapping[str, Any] | None, str]:
    """Verify the contract still exists and carries our own label."""
    return check_owner(provider, ref)


def _fill_link(ref: _ServerRef, instance: Mapping[str, Any]) -> _ServerRef:
    """Merge the provider-confirmed connection fields into *ref*.

    ``fill_from_instance`` starts from *ref*, so ``ssh_key`` and
    ``ssh_host_key`` survive even when the API answer carries no SSH fields.
    """
    filled = fill_from_instance(ref, instance)
    return replace(
        filled,
        server_id=ref.server_id or filled.server_id,
        label=ref.label,
    )


def _lookup_gone(provider: Any, contract_id: str) -> bool:
    """Ask the provider whether *contract_id* disappeared."""
    return lookup_gone(provider, contract_id)


def _journal_row_id(journal: Any, contract_id: str) -> str | None:
    """Look up the journal row bound to *contract_id* when possible."""
    if journal is None:
        return None
    method = getattr(journal, "get_by_contract", None)
    if not callable(method):
        return None
    try:
        row = method(contract_id)
    except Exception:  # noqa: BLE001 — missing journal metadata is harmless
        return None
    value = row.get("id") if isinstance(row, Mapping) else getattr(row, "id", None)
    return value.strip() if isinstance(value, str) and value.strip() else None


def _mark_journal_lost(journal: Any, contract_id: str, reason: str) -> None:
    """Mark the journal row bound to *contract_id* lost, best effort."""
    if journal is None:
        return
    method = getattr(journal, "lost_by_contract", None)
    if not callable(method):
        return
    with contextlib.suppress(Exception):
        method(contract_id, reason)


def _journal_ready(journal: Any, server_id: str | None, ref: _ServerRef) -> None:
    """Record a ready address for an adopted server when the row is known."""
    if journal is None or server_id is None:
        return
    method = getattr(journal, "ready", None)
    if not callable(method):
        return
    try:
        connection = ref.connection()
    except _ArtifactError:
        return
    with contextlib.suppress(Exception):
        method(server_id, connection, None)


def _link_payload(ref: _ServerRef) -> dict[str, Any]:
    """Build the persisted server link of *ref*."""
    payload = ref.link(full=True)
    if ref.server_id:
        payload["server_id"] = ref.server_id
    return payload


def parse_link(raw: object) -> _ServerRef:
    """Parse a persisted link or raise an artifact error."""
    parsed = parse_server_ref(raw)
    if parsed is None:
        raise _ArtifactError("пустая ссылка на сервер")
    return parsed


__all__ = [
    "AdoptResult",
    "adopt_server",
    "parse_link",
    "probe_ref_health",
    "resolve_default_journal",
    "resolve_default_provider",
]
