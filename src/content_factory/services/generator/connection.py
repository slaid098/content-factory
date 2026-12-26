"""ComfyUI connection of one Vast.ai instance JSON.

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
) -> ServerConnection | None:
    """Build the ComfyUI connection from one instance JSON, if the port is open.

    Args:
        contract_id: Vast.ai contract identifier.
        instance: Instance payload of ``vastai show instance``.

    Returns:
        A ready connection, or ``None`` while the public port is not open.
    """
    ip = instance.get("public_ipaddr")
    ports = instance.get("ports")
    entries = ports.get(f"{_COMFY_PORT}/tcp", []) if isinstance(ports, Mapping) else []
    port = entries[0].get("HostPort") if isinstance(entries, list) and entries else None
    if not ip or not port:
        return None
    try:
        port_number = int(str(port))
    except ValueError:
        return None
    return ServerConnection(
        contract_id=str(contract_id),
        ip=str(ip),
        port=port_number,
        gpu=str(instance.get("gpu_name") or "Unknown"),
        image=str(instance.get("image_uuid") or instance.get("image") or ""),
        ssh_host=_text(instance.get("ssh_host")),
        ssh_port=_port(instance.get("ssh_port")),
        ssh_key="",
    )


def _text(raw: object) -> str:
    """Return a stripped string value or an empty string."""
    return raw.strip() if isinstance(raw, str) else ""


def _port(raw: object) -> int | None:
    """Return a valid SSH port or ``None`` for a missing or broken value."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, str) and raw.strip().isdigit():
        raw = int(raw.strip())
    if not isinstance(raw, int) or not 1 <= raw <= 65535:
        return None
    return raw


__all__ = ["connection_from_instance", "instance_env"]
