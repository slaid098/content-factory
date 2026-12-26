"""Pure ownership, address and gone checks of rented Vast.ai servers.

Both the server cube and the durable adoption path of the other GPU cubes
use these helpers so an instance is accepted only when the provider confirms
it and its exact ``content-factory-generator`` label.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from content_factory.exceptions.generator import RentError
from content_factory.services.cubes import generator_ports
from content_factory.services.cubes._shared import _OWN_LABEL, _ServerRef, nonblank_text

GONE_MARKERS = (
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
_OwnershipResult = tuple[str, Mapping[str, Any] | None, str]


def is_gone_error(error: BaseException) -> bool:
    """Return whether a provider error says the instance disappeared."""
    message = str(error).lower()
    return any(marker in message for marker in GONE_MARKERS)


def owner_error(ref: _ServerRef, error: RentError) -> _OwnershipResult:
    """Classify a provider lookup error as gone, permanent or transient."""
    if is_gone_error(error):
        return "lost", None, f"сервер {ref.contract_id} потерян: {error}"
    try:
        permanent = generator_ports.is_permanent_vast_rent_error(error)
    except Exception:  # noqa: BLE001 — classification failure stays transient
        permanent = False
    if permanent:
        return "permanent", None, f"сервер {ref.contract_id} недоступен: {error}"
    return "transient", None, f"сервер {ref.contract_id} недоступен: {error}"


def check_instance_label(
    ref: _ServerRef,
    instance: Mapping[str, Any],
) -> _OwnershipResult:
    """Accept only an instance whose label exactly matches our own."""
    label = instance.get("label")
    if str(label or "") != _OWN_LABEL:
        return "foreign", None, f"сервер {ref.contract_id} имеет чужой или пустой label {label!r}"
    if ref.label is not None and ref.label != _OWN_LABEL:
        return "foreign", None, f"сервер {ref.contract_id} с чужим label {ref.label!r}"
    return "ok", instance, ""


def check_owner(provider: Any, ref: _ServerRef) -> _OwnershipResult:
    """Verify the contract still exists and carries our own label."""
    show = getattr(provider, "show_instance", None)
    if callable(show):
        try:
            instance = show(ref.contract_id)
        except RentError as ex:
            return owner_error(ref, ex)
        except Exception as ex:  # noqa: BLE001 — provider error is not ownership
            return (
                "transient",
                None,
                f"сервер {ref.contract_id} не проверен: {type(ex).__name__}: {ex}",
            )
        if instance is None:
            return "lost", None, f"сервер {ref.contract_id} не найден в аккаунте"
        if isinstance(instance, Mapping):
            return check_instance_label(ref, instance)
        return "transient", None, f"провайдер вернул битый инстанс {ref.contract_id}"
    listing = getattr(provider, "list_instances", None)
    if callable(listing):
        try:
            instances = listing()
        except RentError as ex:
            return owner_error(ref, ex)
        except Exception as ex:  # noqa: BLE001 — provider error is not ownership
            return (
                "transient",
                None,
                f"сервер {ref.contract_id} не проверен: {type(ex).__name__}: {ex}",
            )
        for instance in instances:
            if isinstance(instance, Mapping) and str(instance.get("id") or "") == ref.contract_id:
                return check_instance_label(ref, instance)
        return "lost", None, f"сервер {ref.contract_id} не найден в аккаунте"
    return "foreign", None, f"провайдер не подтвердил владение сервером {ref.contract_id}"


def fill_from_instance(
    ref: _ServerRef,
    instance: Mapping[str, Any] | None,
) -> _ServerRef:
    """Replace connection fields with the provider-confirmed instance only."""
    source = instance if isinstance(instance, Mapping) else {}
    values: dict[str, Any] = {"ip": "", "port": None, "gpu": "", "image": ""}
    try:
        connection = generator_ports.connection_from_instance(ref.contract_id, source)
    except Exception:  # noqa: BLE001 — fall back to the flat fields below
        connection = None
    if connection is not None:
        values.update(ip=connection.ip, port=connection.port)
        if connection.gpu and connection.gpu != "Unknown":
            values["gpu"] = connection.gpu
        values["image"] = connection.image
        ssh_host = getattr(connection, "ssh_host", "")
        if isinstance(ssh_host, str) and ssh_host:
            values["ssh_host"] = ssh_host
        ssh_port = getattr(connection, "ssh_port", None)
        if isinstance(ssh_port, int) and not isinstance(ssh_port, bool) and 1 <= ssh_port <= 65535:
            values["ssh_port"] = ssh_port
        ssh_user = getattr(connection, "ssh_user", "")
        if isinstance(ssh_user, str) and ssh_user:
            values["ssh_user"] = ssh_user
        ssh_host_key = getattr(connection, "ssh_host_key", "")
        if isinstance(ssh_host_key, str) and ssh_host_key:
            values["ssh_host_key"] = ssh_host_key
    else:
        raw_ip = source.get("ip") or source.get("public_ipaddr")
        if isinstance(raw_ip, str) and raw_ip.strip():
            values["ip"] = raw_ip.strip()
        raw_port = source.get("port")
        if isinstance(raw_port, str) and raw_port.strip().isdigit():
            raw_port = int(raw_port.strip())
        if isinstance(raw_port, int) and not isinstance(raw_port, bool) and 1 <= raw_port <= 65535:
            values["port"] = raw_port
    gpu = source.get("gpu_name") or source.get("gpu")
    if isinstance(gpu, str) and gpu.strip():
        values["gpu"] = gpu
    image = source.get("image_uuid") or source.get("image")
    if isinstance(image, str) and image.strip():
        values["image"] = image
    server_id = (
        ref.server_id
        or nonblank_text(source.get("server_id"))
        or nonblank_text(source.get("journal_id"))
    )
    return replace(ref, **values, server_id=server_id)


def lookup_gone(provider: Any, contract_id: str) -> bool:
    """Ask the provider whether *contract_id* disappeared."""
    show = getattr(provider, "show_instance", None)
    if not callable(show):
        return False
    try:
        return show(contract_id) is None
    except RentError as ex:
        return is_gone_error(ex)
    except Exception:  # noqa: BLE001 — provider error is not proof of loss
        return False


__all__ = [
    "GONE_MARKERS",
    "check_instance_label",
    "check_owner",
    "fill_from_instance",
    "is_gone_error",
    "lookup_gone",
    "owner_error",
]
