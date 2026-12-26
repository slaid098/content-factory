"""Connection details, rental filters and price of one rented generator server."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class RentOptions:
    """Vast.ai offer filters of one generator profile."""

    disk_space: int = 80
    gpu_ram: int = 30
    inet_down: int = 500
    inet_up_cost: float = 0.004
    inet_down_cost: float = 0.004


class RentProfile(Protocol):
    """Profile fields a rented server reads, shared by dating and overlays."""

    @property
    def name(self) -> str:
        """Profile name used in logs."""
        ...

    @property
    def gpu(self) -> str:
        """GPU name required by the offers."""
        ...

    @property
    def image(self) -> str:
        """Docker image with ComfyUI."""
        ...

    @property
    def max_cost(self) -> float:
        """Hourly price ceiling of the profile."""
        ...

    @property
    def rent(self) -> RentOptions:
        """Disk and network filters of the offers."""
        ...


@dataclass(frozen=True, slots=True)
class CubeRentProfile:
    """Validated rental profile of the server cube.

    The cube config supplies the profile identity, offer filters and the
    ``ssh`` flag; a rental replaces ``ssh_public_key`` with the public half of
    its per-rental key before asking Vast.ai to create the instance.
    """

    name: str
    gpu: str
    image: str
    max_cost: float
    rent: RentOptions
    ssh: bool = False
    ssh_public_key: str = ""
    retain: bool = False


@dataclass(frozen=True, slots=True)
class ServerConnection:
    """Address and identity of a ready ComfyUI server.

    ``ssh_host``/``ssh_port``/``ssh_user``/``ssh_key`` describe the key-only
    SSH access of the same instance. ``ssh_host_key`` optionally pins the
    public host key from a trusted provider answer. They stay optional: HTTP
    stages work without SSH, and only the file-transition stage requires them.
    """

    contract_id: str
    ip: str
    port: int
    gpu: str
    image: str
    ssh_host: str = ""
    ssh_port: int | None = None
    ssh_user: str = "root"
    ssh_key: str = ""
    ssh_host_key: str = ""

    def url(self) -> str:
        """Return the base URL of the ComfyUI HTTP API."""
        return f"http://{self.ip}:{self.port}"


@dataclass(frozen=True, slots=True)
class ServerInfo:
    """A ready server plus the hourly price of its Vast.ai offer."""

    connection: ServerConnection
    cost_per_hour: float | None = None
