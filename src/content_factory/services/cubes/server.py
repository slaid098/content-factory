"""Server cube: rents or adopts one ready GPU server for a whole batch."""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, cast

from loguru import logger

from content_factory.config.settings import GeneratorSettings, load_generator_settings
from content_factory.exceptions.cubes import CubePermanentError
from content_factory.exceptions.errors import ConfigError
from content_factory.exceptions.generator import JournalError, RentError
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcome,
    CubeOutcomeStatus,
    CubePassport,
    CubeResult,
    WorkType,
)
from content_factory.schemas.generator.server import RentOptions, ServerConnection, ServerInfo
from content_factory.services.cubes import ownership
from content_factory.services.cubes._shared import (
    _OWN_LABEL,
    _ArtifactError,
    _ServerRef,
    is_finite_number,
    parse_server_ref,
    resolve_client,
)
from content_factory.services.cubes.generator_ports import (
    default_comfy_client,
    default_vast_session,
    is_permanent_vast_rent_error,
    vast_healthy,
)
from content_factory.services.cubes.generator_ports import (
    default_server_journal as default_server_journal,
)
from content_factory.services.cubes.generator_ports import (
    default_vast_provider as default_vast_provider,
)
from content_factory.services.cubes.state import (
    block_rent,
    checkpoint,
    clear_server_state,
    current_server_ref,
    item_server_ref,
    load_state,
    mark_server_lost,
    record_server,
    record_session,
    server_gone,
)
from content_factory.services.cubes.validation import validate_unique_items

if TYPE_CHECKING:
    from content_factory.schemas.generator.journal import ServerJournal

_RENT_KEYS = frozenset({"disk_space", "gpu_ram", "inet_down", "inet_up_cost", "inet_down_cost"})
_CONFIG_KEYS = (
    frozenset(
        {
            "profile",
            "name",
            "profile_name",
            "gpu",
            "image",
            "max_cost",
            "rent",
            "rent_options",
            "run_id",
        }
    )
    | _RENT_KEYS
)
_INT_RENT_KEYS = ("disk_space", "gpu_ram", "inet_down")
_FLOAT_RENT_KEYS = ("inet_up_cost", "inet_down_cost")
_PROFILE_KEYS = frozenset({"name", "gpu", "image", "max_cost", "rent", "rent_options"}) | _RENT_KEYS


@dataclass(frozen=True, slots=True)
class _CubeRentProfile:
    """Rent profile fields compatible with ``VastSession`` without ``_Profile``."""

    name: str
    gpu: str
    image: str
    max_cost: float
    rent: RentOptions


def _int_option(raw: object, key: str, minimum: int) -> int:
    """Validate one integer rental filter."""
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise CubePermanentError(f"config.rent.{key} должен быть целым")
    if raw < minimum:
        raise CubePermanentError(f"config.rent.{key} должен быть >= {minimum}")
    return raw


def _cost_option(raw: object, key: str) -> float:
    """Validate one non-negative rental price filter."""
    if not is_finite_number(raw):
        raise CubePermanentError(f"config.rent.{key} должен быть числом")
    value = float(raw)
    if value < 0:
        raise CubePermanentError(f"config.rent.{key} не может быть отрицательным")
    return value


def _parse_rent(raw: object) -> RentOptions:
    """Validate optional rental filters and fill the shared defaults."""
    if raw is None:
        return RentOptions()
    if isinstance(raw, RentOptions):
        return raw
    if not isinstance(raw, Mapping):
        raise CubePermanentError("config.rent должен быть словарём")
    unknown = sorted(str(key) for key in raw if key not in _RENT_KEYS)
    if unknown:
        raise CubePermanentError(f"config.rent: неизвестные ключи {', '.join(unknown)}")
    defaults = RentOptions()
    values: dict[str, Any] = {}
    for key in _INT_RENT_KEYS:
        values[key] = (
            _int_option(raw[key], key, 1 if key == "disk_space" else 0)
            if key in raw
            else getattr(defaults, key)
        )
    for key in _FLOAT_RENT_KEYS:
        values[key] = _cost_option(raw[key], key) if key in raw else getattr(defaults, key)
    return RentOptions(**values)


def _pick_field(nested: Mapping[str, Any], config: Mapping[str, Any], *names: str) -> object:
    """Return the first present non-null field from nested or flat config."""
    for source in (nested, config):
        for name in names:
            if name in source and source[name] is not None:
                return source[name]
    return None


def _build_rent(
    nested: Mapping[str, Any],
    config: Mapping[str, Any],
    rent_raw: object,
) -> RentOptions:
    """Merge nested rent options and flat rental keys into validated options."""
    flat_rent: dict[str, Any] = {}
    for source in (nested, config):
        for key in _RENT_KEYS:
            if key in source and source[key] is not None:
                flat_rent[key] = source[key]
    if isinstance(rent_raw, Mapping):
        merged_rent: object = {**rent_raw, **flat_rent}
    elif rent_raw is None:
        merged_rent = flat_rent or None
    else:
        if flat_rent:
            raise CubePermanentError("config.rent и отдельные параметры аренды расходятся")
        merged_rent = rent_raw
    return _parse_rent(merged_rent)


def _parse_profile(config: Mapping[str, Any]) -> _CubeRentProfile:
    """Validate the profile identity and rental parameters of the config."""
    extra = sorted(
        str(key) for key in config if not isinstance(key, str) or key not in _CONFIG_KEYS
    )
    if extra:
        raise CubePermanentError(f"config кубика server: неизвестные ключи {', '.join(extra)}")
    profile_raw = config.get("profile")
    nested: Mapping[str, Any] = {}
    if isinstance(profile_raw, Mapping):
        nested = profile_raw
        extra_profile = sorted(str(key) for key in nested if key not in _PROFILE_KEYS)
        if extra_profile:
            raise CubePermanentError(
                f"config.profile: неизвестные ключи {', '.join(extra_profile)}"
            )
    elif profile_raw is not None and not isinstance(profile_raw, str):
        raise CubePermanentError("config.profile должен быть строкой или словарём")
    if isinstance(profile_raw, str):
        for alias in ("name", "profile_name"):
            other = config.get(alias)
            if other is not None and other != profile_raw:
                raise CubePermanentError(f"config.profile и config.{alias} расходятся")
        name: object = profile_raw
    else:
        name = _pick_field(nested, config, "name", "profile_name")
    if not isinstance(name, str) or not name.strip():
        raise CubePermanentError("config кубика server: не задано имя профиля")
    gpu = _pick_field(nested, config, "gpu")
    if not isinstance(gpu, str) or not gpu.strip():
        raise CubePermanentError("config кубика server: gpu должен быть непустой строкой")
    image = _pick_field(nested, config, "image")
    if not isinstance(image, str) or not image.strip():
        raise CubePermanentError("config кубика server: image должен быть непустой строкой")
    max_cost = _pick_field(nested, config, "max_cost")
    if not is_finite_number(max_cost) or float(max_cost) <= 0:
        raise CubePermanentError("config кубика server: max_cost должен быть положительным числом")
    rent = _build_rent(nested, config, _pick_field(nested, config, "rent", "rent_options"))
    return _CubeRentProfile(
        name=name.strip(),
        gpu=gpu.strip(),
        image=image.strip(),
        max_cost=float(max_cost),
        rent=rent,
    )


def _parse_run_id(config: Mapping[str, Any], fallback: str | None) -> str | None:
    """Validate the optional journal run identifier."""
    if "run_id" not in config or config.get("run_id") is None:
        return fallback
    value = config.get("run_id")
    if not isinstance(value, str) or not value.strip():
        raise CubePermanentError("config.run_id должен быть непустой строкой")
    return value.strip()


def _outcomes(
    items: Sequence[CubeItem],
    status: CubeOutcomeStatus,
    reason: str,
    *,
    outputs: Mapping[str, Any] | None = None,
) -> CubeResult:
    """Build one identical outcome for every item of the batch."""
    payload = dict(outputs or {})
    return CubeResult(
        outcomes=tuple(
            CubeOutcome(
                key=item.key,
                status=status,
                outputs=dict(payload) if status is CubeOutcomeStatus.OK else {},
                reason=None if status is CubeOutcomeStatus.OK else reason,
            )
            for item in items
        )
    )


def _connection_of(info: Any) -> ServerConnection:
    """Extract the ready connection from ``ServerInfo`` or a direct connection."""
    connection = getattr(info, "connection", info)
    if isinstance(connection, ServerConnection):
        return connection
    if isinstance(connection, Mapping):
        raw_contract = connection.get("contract_id")
        raw_ip = connection.get("ip")
        raw_port = connection.get("port")
        if isinstance(raw_contract, str) and isinstance(raw_ip, str):
            try:
                port_number = int(raw_port)  # type: ignore[arg-type]
            except (TypeError, ValueError) as ex:
                raise TypeError("сессия аренды вернула неверный порт") from ex
            return ServerConnection(
                contract_id=raw_contract,
                ip=raw_ip,
                port=port_number,
                gpu=str(connection.get("gpu") or ""),
                image=str(connection.get("image") or ""),
            )
    if all(hasattr(connection, name) for name in ("contract_id", "ip", "port")):
        return ServerConnection(
            contract_id=str(connection.contract_id),
            ip=str(connection.ip),
            port=int(connection.port),
            gpu=str(getattr(connection, "gpu", "")),
            image=str(getattr(connection, "image", "")),
        )
    raise TypeError("сессия аренды вернула неизвестный тип соединения")


class ServerCube:
    """Generator cube that provides one ready GPU server for the whole batch."""

    def __init__(
        self,
        settings: GeneratorSettings | None = None,
        *,
        provider: Any = None,
        journal: Any = None,
        session_factory: Callable[[Any, GeneratorSettings], Any] | None = None,
        client_factory: Callable[[ServerConnection], Any] | None = None,
        transport: Any = None,
        client: Any = None,
        healthy: Callable[[ServerConnection], bool] | None = None,
        health: Callable[[ServerConnection], bool] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        run_id: str | None = None,
    ) -> None:
        """Store settings and optional external ports for hermetic tests."""
        self._settings = settings
        self._provider = provider
        self._journal = journal
        self._session_factory = session_factory
        self._client_factory = client_factory
        self._transport = transport
        self._client = client
        self._healthy = healthy if healthy is not None else health
        self._sleep = sleep
        self._clock = clock
        self._run_id = run_id
        self._last_session: Any = None

    @property
    def passport(self) -> CubePassport:
        """Passport of the server cube."""
        return _PASSPORT

    @property
    def last_session(self) -> Any:
        """Rented session of the last run; teardown belongs to the caller."""
        return self._last_session

    @property
    def session(self) -> Any:
        """Alias of :attr:`last_session`."""
        return self._last_session

    def run(
        self,
        items: Sequence[CubeItem],
        config: Mapping[str, Any],
        *,
        context: CubeContext,
    ) -> CubeResult:
        """Provide one ready server for every item of *items*."""
        validate_unique_items(items)
        if not isinstance(config, Mapping):
            raise CubePermanentError("config кубика server должен быть словарём")
        profile = _parse_profile(config)
        run_id = _pass_run_id(context) or _parse_run_id(config, self._run_id)
        if not items:
            return CubeResult(outcomes=())
        adopt = self._adopt_ref(items)
        try:
            settings = self._settings or load_generator_settings()
        except ConfigError as ex:
            raise CubePermanentError(f"настройки генератора недоступны: {ex}") from ex
        settings = settings.model_copy(update={"rent_pool_size": 1})
        journal = self._journal if self._journal is not None else self._make_journal(context)
        if adopt is not None:
            return self._run_adopt(items, profile, journal, adopt, context)
        pass_ref = current_server_ref(context)
        if pass_ref is not None:
            return self._run_adopt(items, profile, journal, pass_ref, context)
        candidate = self._take_candidate(context, profile.name)
        if candidate is not None:
            return self._run_adopt(items, profile, journal, candidate, context)
        if not self._rent_allowed(context, profile.name):
            return _outcomes(
                items,
                CubeOutcomeStatus.RETRY,
                "аренда сервера в этом проходе уже недоступна",
            )
        return self._run_rent(items, profile, settings, journal, run_id, context)

    def _adopt_ref(self, items: Sequence[CubeItem]) -> _ServerRef | None:
        """Read one own server reference shared by the input items."""
        refs: list[_ServerRef] = []
        for item in items:
            try:
                ref = item_server_ref(item)
            except _ArtifactError as ex:
                raise CubePermanentError(str(ex)) from ex
            if ref is not None:
                refs.append(ref)
        contracts = {ref.contract_id for ref in refs}
        if len(contracts) > 1:
            listed = ", ".join(sorted(contracts))
            raise CubePermanentError(f"в батче смешаны разные server.contract_id: {listed}")
        return refs[0] if refs else None

    def _take_candidate(
        self,
        context: CubeContext,
        profile_name: str | None = None,
    ) -> _ServerRef | None:
        """Take a journal adoption candidate offered by the worker pass."""
        tracker = context.servers
        take = getattr(tracker, "take_candidate", None)
        if not callable(take):
            return None
        try:
            try:
                entry = take(profile=profile_name)
            except TypeError:
                entry = take()
        except Exception:  # noqa: BLE001 — a broken tracker candidate is ignored
            return None
        if entry is None:
            return None
        raw = getattr(entry, "link", entry)
        try:
            return parse_server_ref(raw)
        except _ArtifactError as ex:
            raise CubePermanentError(str(ex)) from ex

    def _rent_allowed(self, context: CubeContext, profile: str | None = None) -> bool:
        """Return whether this pass may still rent a new server."""
        tracker = context.servers
        method = getattr(tracker, "rent_allowed", None)
        if not callable(method):
            return True
        try:
            try:
                return bool(method(profile))
            except TypeError:
                return bool(method())
        except Exception:  # noqa: BLE001 — fail closed when tracking is broken
            return False

    def _make_journal(self, context: CubeContext) -> ServerJournal:
        """Build the production journal bound to the context data directory."""
        tracker = context.servers
        journal_for = getattr(tracker, "journal_for", None)
        if callable(journal_for):
            try:
                configured = journal_for("")
            except Exception:  # noqa: BLE001 — broken tracker falls back to default
                configured = None
            if configured is not None:
                return cast("ServerJournal", configured)
        return default_server_journal(context.data_dir)

    def _resolve_provider(self, settings: GeneratorSettings) -> Any:
        """Return the injected provider or build a token-backed one."""
        if self._provider is not None:
            return self._provider
        token = ""
        if settings.vast_api_token is not None:
            token = settings.vast_api_token.get_secret_value().strip()
        if not token:
            raise CubePermanentError("не задан VAST_API_TOKEN для аренды сервера")
        provider = default_vast_provider(token)
        self._provider = provider
        return provider

    def _client_for(self, connection: ServerConnection) -> tuple[Any, bool]:
        """Return a ComfyUI transport of *connection* and whether it is owned."""
        return resolve_client(
            self._transport,
            self._client,
            self._client_factory,
            connection,
            marker="system_stats",
            default_factory=default_comfy_client,
        )

    def _has_injected_comfy(self) -> bool:
        """Return whether a ComfyUI transport or factory was injected."""
        return any(
            value is not None for value in (self._transport, self._client, self._client_factory)
        )

    def _probe_health(self, connection: ServerConnection) -> bool:
        """Check ``/system_stats`` with injected or legacy health probes."""
        if self._healthy is not None:
            try:
                return bool(self._healthy(connection))
            except Exception:  # noqa: BLE001 — any health failure means not ready
                return False
        if self._has_injected_comfy():
            return self._probe_client_health(connection)
        try:
            return vast_healthy(connection)
        except Exception:  # noqa: BLE001 — network health failure means not ready
            return False

    def _probe_client_health(self, connection: ServerConnection) -> bool:
        """Call ``system_stats`` on the injected ComfyUI transport."""
        client: Any = None
        owned = False
        try:
            client, owned = self._client_for(connection)
            stats = getattr(client, "system_stats", None)
            if not callable(stats):
                return False
            result = stats()
        except Exception:  # noqa: BLE001 — any transport failure means not ready
            return False
        finally:
            if owned and client is not None:
                close = getattr(client, "close", None)
                if callable(close):
                    with contextlib.suppress(Exception):
                        close()
        return result is not None and result is not False

    def _run_rent(
        self,
        items: Sequence[CubeItem],
        profile: _CubeRentProfile,
        settings: GeneratorSettings,
        journal: ServerJournal,
        run_id: str | None,
        context: CubeContext,
    ) -> CubeResult:
        """Rent one server through VastSession and share its link."""
        try:
            provider = self._rent_provider(settings, context)
            session = self._build_session(profile, settings, provider, journal, run_id)
            record_session(context, session)
            info = session.open()
        except CubePermanentError:
            raise
        except RentError as ex:
            if self._is_permanent_rent_error(ex):
                raise CubePermanentError(str(ex)) from ex
            return _outcomes(items, CubeOutcomeStatus.RETRY, str(ex))
        except JournalError as ex:
            return _outcomes(items, CubeOutcomeStatus.RETRY, str(ex))
        except Exception as ex:  # noqa: BLE001 — every item gets an explicit verdict
            return _outcomes(
                items,
                CubeOutcomeStatus.RETRY,
                f"{type(ex).__name__}: {ex}",
            )
        return self._finish_rent(items, info, provider, journal, session, context)

    def _rent_provider(
        self,
        settings: GeneratorSettings,
        context: CubeContext,
    ) -> Any:
        """Resolve the provider used by one VastSession rental."""
        if self._session_factory is not None:
            return self._provider
        return self._provider or self._tracker_provider(context) or self._resolve_provider(settings)

    def _finish_rent(
        self,
        items: Sequence[CubeItem],
        info: ServerInfo,
        provider: Any,
        journal: ServerJournal,
        session: Any,
        context: CubeContext,
    ) -> CubeResult:
        """Register and persist the server returned by a successful rental."""
        try:
            connection = _connection_of(info)
        except Exception as ex:  # noqa: BLE001 — a broken session response is permanent
            return _outcomes(items, CubeOutcomeStatus.FAILED, f"{type(ex).__name__}: {ex}")
        ref = _ServerRef(
            contract_id=connection.contract_id,
            ip=connection.ip,
            port=connection.port,
            gpu=connection.gpu,
            image=connection.image,
        )
        server_id = self._server_id(session, journal, ref.contract_id)
        link = self._link_payload(ref, server_id)
        record_server(
            context,
            ref,
            provider=provider,
            journal=journal,
            session=session,
            adopted=False,
            server_id=server_id,
            link=link,
        )
        error = self._persist_links(context, items, link, "сервер арендован")
        if error is not None:
            return _outcomes(items, CubeOutcomeStatus.RETRY, error)
        return _outcomes(items, CubeOutcomeStatus.OK, "", outputs={"server": ref.link()})

    def _server_id(self, session: Any, journal: Any, contract_id: str) -> str | None:
        """Resolve the journal row id of a rented contract when available."""
        method = getattr(session, "server_id_for", None)
        if callable(method):
            try:
                value = method(contract_id)
            except Exception:  # noqa: BLE001 — journal id is best effort
                value = None
            if isinstance(value, str) and value.strip():
                return value.strip()
        lookup = getattr(journal, "get_by_contract", None)
        if callable(lookup):
            try:
                row = lookup(contract_id)
            except Exception:  # noqa: BLE001 — journal id is best effort
                row = None
            value = row.get("id") if isinstance(row, Mapping) else getattr(row, "id", None)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    def _journal_server_id(self, journal: Any, contract_id: str) -> str | None:
        """Resolve the journal row id bound to *contract_id*, when available."""
        lookup = getattr(journal, "get_by_contract", None)
        if not callable(lookup):
            return None
        try:
            row = lookup(contract_id)
        except Exception:  # noqa: BLE001 — journal id is best effort
            return None
        value = row.get("id") if isinstance(row, Mapping) else getattr(row, "id", None)
        return value.strip() if isinstance(value, str) and value.strip() else None

    def _link_payload(self, ref: _ServerRef, server_id: str | None) -> dict[str, Any]:
        """Build the durable server link stored in item state and journal."""
        link = ref.link(full=True)
        if server_id:
            link["server_id"] = server_id
        return link

    def _persist_links(
        self,
        context: CubeContext,
        items: Sequence[CubeItem],
        link: Mapping[str, Any],
        reason: str,
    ) -> str | None:
        """Checkpoint the server link into the state of every batch item."""
        for item in items:
            state = load_state(item)
            state["server"] = dict(link)
            try:
                saved = checkpoint(
                    context,
                    item.key,
                    state,
                    reason=reason,
                    data={"server": dict(link), "contract_id": link.get("contract_id")},
                )
            except Exception as ex:  # noqa: BLE001 — a lost checkpoint is a retry
                return f"не удалось сохранить ссылку на сервер: {type(ex).__name__}: {ex}"
            if not saved:
                return "состояние элемента не сохранено: аренда элемента потеряна"
        return None

    def _clear_links(
        self,
        context: CubeContext,
        items: Sequence[CubeItem],
        reason: str,
    ) -> None:
        """Drop a lost own server link from every item state."""
        for item in items:
            state = clear_server_state(load_state(item))
            try:
                checkpoint(context, item.key, state, reason=reason)
            except Exception as ex:  # noqa: BLE001 — loss outcome stays retry either way
                logger.bind(
                    item=item.key,
                    error=str(ex),
                    error_type=type(ex).__name__,
                ).warning("Не удалось очистить ссылку на потерянный сервер: {}", ex)
                continue

    def _build_session(
        self,
        profile: _CubeRentProfile,
        settings: GeneratorSettings,
        provider: Any,
        journal: ServerJournal,
        run_id: str | None,
    ) -> Any:
        """Build the rental session or use the injected session factory."""
        if self._session_factory is not None:
            session = self._session_factory(profile, settings)
        else:
            session = default_vast_session(
                profile,
                settings,
                provider=provider,
                journal=journal,
                run_id=run_id,
                sleep=self._sleep,
                clock=self._clock,
                healthy=self._probe_health,
            )
        self._last_session = session
        return session

    def _is_permanent_rent_error(self, error: RentError) -> bool:
        """Distinguish permanent provider auth errors from temporary failures."""
        return is_permanent_vast_rent_error(error)

    def _run_adopt(
        self,
        items: Sequence[CubeItem],
        profile: _CubeRentProfile,
        journal: ServerJournal,
        ref: _ServerRef,
        context: CubeContext | None = None,
    ) -> CubeResult:
        """Check an existing own server and reuse it or declare it lost."""
        if ref.label is not None and ref.label != _OWN_LABEL:
            return _outcomes(
                items,
                CubeOutcomeStatus.FAILED,
                f"сервер {ref.contract_id} с чужим label {ref.label!r}",
            )
        try:
            provider = self._resolve_provider_for_adopt(context)
        except CubePermanentError as ex:
            if context is not None:
                block_rent(context)
            reason = f"сервер {ref.contract_id} не проверен: {ex}"
            return _outcomes(items, CubeOutcomeStatus.RETRY, reason)
        state, instance, reason = self._check_owner(provider, ref)
        if state != "ok":
            return self._adopt_owner_failure(items, journal, ref, context, state, reason)
        return self._adopt_live(items, profile, journal, ref, context, provider, instance)

    def _adopt_owner_failure(
        self,
        items: Sequence[CubeItem],
        journal: ServerJournal,
        ref: _ServerRef,
        context: CubeContext | None,
        state: str,
        reason: str,
    ) -> CubeResult:
        """Map an ownership check failure to a failed or retry verdict."""
        if state == "lost":
            self._mark_lost(journal, ref, reason)
            if context is not None:
                mark_server_lost(context, ref.contract_id, reason)
                self._clear_links(context, items, "сервер потерян")
            return _outcomes(items, CubeOutcomeStatus.RETRY, reason)
        if context is not None:
            block_rent(context)
        if state in {"foreign", "permanent"}:
            return _outcomes(items, CubeOutcomeStatus.FAILED, reason)
        return _outcomes(items, CubeOutcomeStatus.RETRY, reason)

    def _adopt_live(
        self,
        items: Sequence[CubeItem],
        profile: _CubeRentProfile,
        journal: ServerJournal,
        ref: _ServerRef,
        context: CubeContext | None,
        provider: Any,
        instance: Mapping[str, Any] | None,
    ) -> CubeResult:
        """Probe and register an existing own server confirmed by the provider."""
        filled = self._fill_from_instance(ref, instance)
        if not filled.gpu:
            filled = replace(filled, gpu=profile.gpu)
        if not filled.image:
            filled = replace(filled, image=profile.image)
        server_id = (
            ref.server_id
            or filled.server_id
            or self._journal_server_id(journal, filled.contract_id)
        )
        link = self._link_payload(filled, server_id)
        try:
            connection = filled.connection()
        except _ArtifactError as ex:
            if context is not None:
                self._track_unusable(context, filled, provider, journal, link, server_id)
            return _outcomes(
                items,
                CubeOutcomeStatus.RETRY,
                f"сервер {filled.contract_id} ещё не готов: {ex}",
            )
        if not self._probe_health(connection):
            return self._adopt_unhealthy(items, journal, filled, context, provider, link, server_id)
        if context is not None:
            record_server(
                context,
                filled,
                provider=provider,
                journal=journal,
                adopted=True,
                server_id=server_id,
                link=link,
            )
            if server_id:
                ready = getattr(journal, "ready", None)
                if callable(ready):
                    with contextlib.suppress(Exception):
                        ready(server_id, connection, None)
            error = self._persist_links(context, items, link, "сервер подхвачен")
            if error is not None:
                return _outcomes(items, CubeOutcomeStatus.RETRY, error)
        return _outcomes(
            items,
            CubeOutcomeStatus.OK,
            "",
            outputs={"server": filled.link()},
        )

    def _adopt_unhealthy(
        self,
        items: Sequence[CubeItem],
        journal: ServerJournal,
        filled: _ServerRef,
        context: CubeContext | None,
        provider: Any,
        link: Mapping[str, Any],
        server_id: str | None,
    ) -> CubeResult:
        """Handle a confirmed own server that failed its health probe."""
        reason = f"сервер {filled.contract_id} не отвечает на system_stats"
        if context is not None and server_gone(context, filled.contract_id):
            reason = f"сервер {filled.contract_id} потерян: {reason}"
            self._mark_lost(journal, filled, reason)
            mark_server_lost(context, filled.contract_id, reason)
            self._clear_links(context, items, "сервер потерян")
            return _outcomes(items, CubeOutcomeStatus.RETRY, reason)
        if context is not None:
            self._track_unusable(context, filled, provider, journal, link, server_id)
        return _outcomes(items, CubeOutcomeStatus.RETRY, reason)

    def _track_unusable(
        self,
        context: CubeContext,
        ref: _ServerRef,
        provider: Any,
        journal: ServerJournal,
        link: Mapping[str, Any],
        server_id: str | None,
    ) -> None:
        """Track an own server that failed health so it is torn down in finally."""
        block_rent(context)
        record_server(
            context,
            ref,
            provider=provider,
            journal=journal,
            adopted=True,
            server_id=server_id,
            link=link,
            primary=False,
            validated=False,
        )

    def _tracker_provider(self, context: CubeContext | None) -> Any:
        """Return the provider supplied by the per-pass tracker, when any."""
        if context is None:
            return None
        method = getattr(context.servers, "provider_for", None)
        if not callable(method):
            return None
        try:
            return method("")
        except Exception:  # noqa: BLE001 — a broken tracker has no provider
            return None

    def _resolve_provider_for_adopt(self, context: CubeContext | None = None) -> Any:
        """Return the provider, requiring an explicit or token-backed one."""
        if self._provider is not None:
            return self._provider
        tracked = self._tracker_provider(context)
        if tracked is not None:
            return tracked
        try:
            settings = self._settings or load_generator_settings()
        except ConfigError as ex:
            raise CubePermanentError(f"настройки генератора недоступны: {ex}") from ex
        return self._resolve_provider(settings)

    def _check_owner(
        self,
        provider: Any,
        ref: _ServerRef,
    ) -> tuple[str, Mapping[str, Any] | None, str]:
        """Verify the contract belongs to this factory and still exists."""
        return ownership.check_owner(provider, ref)

    def _owner_error(
        self,
        ref: _ServerRef,
        error: RentError,
    ) -> tuple[str, Mapping[str, Any] | None, str]:
        """Classify a provider lookup error: gone, permanent or transient."""
        return ownership.owner_error(ref, error)

    def _check_instance_label(
        self,
        ref: _ServerRef,
        instance: Mapping[str, Any],
    ) -> tuple[str, Mapping[str, Any] | None, str]:
        """Accept only an instance whose label exactly matches our own."""
        return ownership.check_instance_label(ref, instance)

    def _fill_from_instance(
        self,
        ref: _ServerRef,
        instance: Mapping[str, Any] | None,
    ) -> _ServerRef:
        """Replace connection fields with the provider-confirmed instance only."""
        return ownership.fill_from_instance(ref, instance)

    def _mark_lost(self, journal: ServerJournal, ref: _ServerRef, reason: str) -> None:
        """Mark the row bound to the verified contract_id lost."""
        try:
            by_contract = getattr(journal, "lost_by_contract", None)
            if callable(by_contract):
                by_contract(ref.contract_id, reason)
                return
            lookup = getattr(journal, "get_by_contract", None)
            if callable(lookup):
                row = lookup(ref.contract_id)
                row_id = row.get("id") if isinstance(row, Mapping) else getattr(row, "id", None)
                row_contract = (
                    row.get("contract_id")
                    if isinstance(row, Mapping)
                    else getattr(row, "contract_id", None)
                )
                if isinstance(row_id, str) and row_contract == ref.contract_id:
                    journal.lost(row_id, reason)
                    return
            logger.bind(contract_id=ref.contract_id).warning(
                "Журнал не привязал строку к contract_id; lost не записан"
            )
        except Exception as ex:  # noqa: BLE001 — journal failure must not lose retry
            logger.bind(contract_id=ref.contract_id, error=str(ex)).warning(
                "Не удалось записать lost в журнал серверов"
            )


def _pass_run_id(context: CubeContext) -> str | None:
    """Return the journal run id marker of the worker pass, when present."""
    tracker = context.servers
    method = getattr(tracker, "run_id", None)
    if not callable(method):
        return None
    try:
        value = method()
    except Exception:  # noqa: BLE001 — a broken tracker falls back to legacy id
        return None
    return value.strip() if isinstance(value, str) and value.strip() else None


_PASSPORT = CubePassport(
    name="server",
    work_type=WorkType.GENERATE,
    description="Аренда или переиспользование одного GPU-сервера Vast.ai для батча.",
)


__all__ = ["ServerCube"]
