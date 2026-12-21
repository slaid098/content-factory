"""Server cube: rents or adopts one ready GPU server for a whole batch."""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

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
from content_factory.schemas.generator.server import RentOptions, ServerConnection
from content_factory.services.cubes._shared import (
    _OWN_LABEL,
    _ArtifactError,
    _ServerRef,
    extract_server_ref,
    is_finite_number,
    resolve_client,
)
from content_factory.services.cubes.generator_ports import (
    connection_from_instance,
    default_comfy_client,
    default_server_journal,
    default_vast_provider,
    default_vast_session,
    is_permanent_vast_rent_error,
    vast_healthy,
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
_GONE_MARKERS = (
    "not found",
    "notfound",
    "does not exist",
    "no such instance",
    "already destroyed",
    "already deleted",
    "already gone",
    "no longer exists",
    "не найден",
)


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


def _is_gone(error: BaseException) -> bool:
    """Return whether a provider error says the instance disappeared."""
    message = str(error).lower()
    return any(marker in message for marker in _GONE_MARKERS)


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
        run_id = _parse_run_id(config, self._run_id)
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
            return self._run_adopt(items, profile, journal, adopt)
        return self._run_rent(items, profile, settings, journal, run_id)

    def _adopt_ref(self, items: Sequence[CubeItem]) -> _ServerRef | None:
        """Read one own server reference shared by the input items."""
        refs: list[_ServerRef] = []
        for item in items:
            try:
                ref = extract_server_ref(item.inputs)
            except _ArtifactError as ex:
                raise CubePermanentError(str(ex)) from ex
            if ref is not None:
                refs.append(ref)
        contracts = {ref.contract_id for ref in refs}
        if len(contracts) > 1:
            listed = ", ".join(sorted(contracts))
            raise CubePermanentError(f"в батче смешаны разные server.contract_id: {listed}")
        return refs[0] if refs else None

    def _make_journal(self, context: CubeContext) -> ServerJournal:
        """Build the production journal bound to the context data directory."""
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
    ) -> CubeResult:
        """Rent one server through VastSession and share its link."""
        try:
            provider = (
                self._provider
                if self._session_factory is not None
                else self._resolve_provider(settings)
            )
            session = self._build_session(profile, settings, provider, journal, run_id)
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
        return _outcomes(items, CubeOutcomeStatus.OK, "", outputs={"server": ref.link()})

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
    ) -> CubeResult:
        """Check an existing own server and reuse it or declare it lost."""
        if ref.label is not None and ref.label != _OWN_LABEL:
            return _outcomes(
                items,
                CubeOutcomeStatus.FAILED,
                f"сервер {ref.contract_id} с чужим label {ref.label!r}",
            )
        provider = self._resolve_provider_for_adopt()
        state, instance, reason = self._check_owner(provider, ref)
        if state in {"foreign", "permanent"}:
            return _outcomes(items, CubeOutcomeStatus.FAILED, reason)
        if state == "transient":
            return _outcomes(items, CubeOutcomeStatus.RETRY, reason)
        if state == "lost":
            self._mark_lost(journal, ref, reason)
            return _outcomes(items, CubeOutcomeStatus.RETRY, reason)
        filled = self._fill_from_instance(ref, instance)
        if not filled.gpu:
            filled = replace(filled, gpu=profile.gpu)
        if not filled.image:
            filled = replace(filled, image=profile.image)
        try:
            connection = filled.connection()
        except _ArtifactError as ex:
            return _outcomes(
                items,
                CubeOutcomeStatus.RETRY,
                f"сервер {filled.contract_id} ещё не готов: {ex}",
            )
        if not self._probe_health(connection):
            return _outcomes(
                items,
                CubeOutcomeStatus.RETRY,
                f"сервер {filled.contract_id} не отвечает на system_stats",
            )
        return _outcomes(
            items,
            CubeOutcomeStatus.OK,
            "",
            outputs={"server": filled.link()},
        )

    def _resolve_provider_for_adopt(self) -> Any:
        """Return the provider, requiring an explicit or token-backed one."""
        if self._provider is not None:
            return self._provider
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
        show = getattr(provider, "show_instance", None)
        if callable(show):
            try:
                instance = show(ref.contract_id)
            except RentError as ex:
                return self._owner_error(ref, ex)
            except Exception as ex:  # noqa: BLE001 — provider error is not ownership
                return (
                    "transient",
                    None,
                    f"сервер {ref.contract_id} не проверен: {type(ex).__name__}: {ex}",
                )
            if instance is None:
                return "lost", None, f"сервер {ref.contract_id} не найден в аккаунте"
            if isinstance(instance, Mapping):
                return self._check_instance_label(ref, instance)
            return "transient", None, f"провайдер вернул битый инстанс {ref.contract_id}"
        listing = getattr(provider, "list_instances", None)
        if callable(listing):
            try:
                instances = listing()
            except RentError as ex:
                return self._owner_error(ref, ex)
            except Exception as ex:  # noqa: BLE001 — provider error is not ownership
                return (
                    "transient",
                    None,
                    f"сервер {ref.contract_id} не проверен: {type(ex).__name__}: {ex}",
                )
            for instance in instances:
                if not isinstance(instance, Mapping):
                    continue
                if str(instance.get("id") or "") == ref.contract_id:
                    return self._check_instance_label(ref, instance)
            return "lost", None, f"сервер {ref.contract_id} не найден в аккаунте"
        return (
            "foreign",
            None,
            f"провайдер не подтвердил владение сервером {ref.contract_id}",
        )

    def _owner_error(
        self,
        ref: _ServerRef,
        error: RentError,
    ) -> tuple[str, Mapping[str, Any] | None, str]:
        """Classify a provider lookup error: gone, permanent or transient."""
        if _is_gone(error):
            return "lost", None, f"сервер {ref.contract_id} потерян: {error}"
        if self._is_permanent_rent_error(error):
            return "permanent", None, f"сервер {ref.contract_id} недоступен: {error}"
        return "transient", None, f"сервер {ref.contract_id} недоступен: {error}"

    def _check_instance_label(
        self,
        ref: _ServerRef,
        instance: Mapping[str, Any],
    ) -> tuple[str, Mapping[str, Any] | None, str]:
        """Accept only an instance whose label exactly matches our own."""
        label = instance.get("label")
        if str(label or "") != _OWN_LABEL:
            return (
                "foreign",
                None,
                f"сервер {ref.contract_id} имеет чужой или пустой label {label!r}",
            )
        if ref.label is not None and ref.label != _OWN_LABEL:
            return (
                "foreign",
                None,
                f"сервер {ref.contract_id} с чужим label {ref.label!r}",
            )
        return "ok", instance, ""

    def _fill_from_instance(
        self,
        ref: _ServerRef,
        instance: Mapping[str, Any] | None,
    ) -> _ServerRef:
        """Replace connection fields with the provider-confirmed instance only."""
        source = instance if isinstance(instance, Mapping) else {}
        values: dict[str, Any] = {"ip": "", "port": None, "gpu": "", "image": ""}
        try:
            connection = connection_from_instance(ref.contract_id, source)
        except Exception:  # noqa: BLE001 — fall back to the flat fields below
            connection = None
        if connection is not None:
            values.update(ip=connection.ip, port=connection.port)
            if connection.gpu and connection.gpu != "Unknown":
                values["gpu"] = connection.gpu
            values["image"] = connection.image
        else:
            raw_ip = source.get("ip") or source.get("public_ipaddr")
            if isinstance(raw_ip, str) and raw_ip.strip():
                values["ip"] = raw_ip.strip()
            raw_port = source.get("port")
            if isinstance(raw_port, str) and raw_port.strip().isdigit():
                raw_port = int(raw_port.strip())
            if (
                isinstance(raw_port, int)
                and not isinstance(raw_port, bool)
                and 1 <= raw_port <= 65535
            ):
                values["port"] = raw_port
        gpu = source.get("gpu_name") or source.get("gpu")
        if isinstance(gpu, str) and gpu.strip():
            values["gpu"] = gpu
        image = source.get("image_uuid") or source.get("image")
        if isinstance(image, str) and image.strip():
            values["image"] = image
        return replace(ref, **values)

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


_PASSPORT = CubePassport(
    name="server",
    work_type=WorkType.GENERATE,
    description="Аренда или переиспользование одного GPU-сервера Vast.ai для батча.",
)


__all__ = ["ServerCube"]
