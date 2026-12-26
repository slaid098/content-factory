"""ComfyUI and SSH connection of one Vast.ai instance JSON.

The builder stays outside ``vast.py`` so the rental session and the cube
ownership helpers share it without growing the session module. Besides the
HTTP address it carries the key-only SSH endpoint used by the encode-to-sample
file transition; both values are optional on older instance payloads.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from content_factory.schemas.generator.server import RentProfile, ServerConnection

_COMFY_PORT = "8188"
_SSH_PORT = "22"
_DEFAULT_SSH_USER = "root"


def instance_env(profile: RentProfile) -> dict[str, str]:
    """Build the container environment of one rented instance.

    The image appends ``SSH_PUBLIC_KEY`` to ``authorized_keys`` only when the
    profile carries a per-rental key; without ``ssh`` the variable is absent.
    """
    env = {"OPEN_BUTTON_TOKEN": "comfy"}
    public_key = getattr(profile, "ssh_public_key", "")
    if isinstance(public_key, str) and public_key.strip():
        env["SSH_PUBLIC_KEY"] = public_key.strip()
    return env


def connection_from_instance(
    contract_id: str,
    instance: Mapping[str, Any],
    *,
    ssh_key: str = "",
) -> ServerConnection | None:
    """Build the ComfyUI connection from one instance JSON, if the port is open.

    Args:
        contract_id: Vast.ai contract identifier.
        instance: Instance payload of ``vastai show instance``.
        ssh_key: Local private-key path of the rental, when already known.

    Returns:
        A ready connection, or ``None`` while the public port is not open.
    """
    ip = _text(instance.get("public_ipaddr"))
    comfy_port = _host_port(instance, _COMFY_PORT)
    if not ip or comfy_port is None:
        return None
    ssh_host, ssh_port = _ssh_endpoint(instance, ip)
    return ServerConnection(
        contract_id=str(contract_id),
        ip=ip,
        port=comfy_port,
        gpu=str(instance.get("gpu_name") or "Unknown"),
        image=str(instance.get("image_uuid") or instance.get("image") or ""),
        ssh_host=ssh_host,
        ssh_port=ssh_port,
        ssh_user=_text(instance.get("ssh_user")) or _DEFAULT_SSH_USER,
        ssh_key=ssh_key,
        ssh_host_key=_text(instance.get("ssh_host_key")),
    )


def _ssh_endpoint(instance: Mapping[str, Any], ip: str) -> tuple[str, int | None]:
    """Resolve the SSH host and port from the proxy fields or the port map."""
    host = _text(instance.get("ssh_host"))
    port = _port(instance.get("ssh_port"))
    if host and port is not None:
        return host, port
    direct = _host_port(instance, _SSH_PORT)
    if direct is not None:
        return ip, direct
    return host, port


def _host_port(instance: Mapping[str, Any], service: str) -> int | None:
    """Return the first public host port mapped to *service*."""
    ports = instance.get("ports")
    entries = ports.get(f"{service}/tcp", []) if isinstance(ports, Mapping) else []
    if not isinstance(entries, list) or not entries:
        return None
    first = entries[0]
    if not isinstance(first, Mapping):
        return None
    return _port(first.get("HostPort"))


def _text(raw: object) -> str:
    """Return a stripped string value or an empty string."""
    return raw.strip() if isinstance(raw, str) else ""


def _port(raw: object) -> int | None:
    """Return a valid TCP port or ``None`` for a missing or broken value."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, str) and raw.strip().isdigit():
        raw = int(raw.strip())
    if not isinstance(raw, int) or not 1 <= raw <= 65535:
        return None
    return raw


__all__ = ["connection_from_instance", "instance_env"]
