"""Rent profile of the server cube: parsing and durable normalization.

The cube config carries the profile identity, the offer filters and two
opt-in flags. ``retain`` keeps one lease alive across recipe ticks while any
unfinished item still references its contract. ``ssh`` generates a per-rental
ed25519 key so the encode-to-sample file transition can move artifacts inside
the ComfyUI container.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

from content_factory.exceptions.cubes import CubePermanentError
from content_factory.schemas.generator.server import RentOptions
from content_factory.services.cubes._shared import is_finite_number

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
            "retain",
            "ssh",
        }
    )
    | _RENT_KEYS
)
_INT_RENT_KEYS = ("disk_space", "gpu_ram", "inet_down")
_FLOAT_RENT_KEYS = ("inet_up_cost", "inet_down_cost")
_PROFILE_KEYS = (
    frozenset({"name", "gpu", "image", "max_cost", "rent", "rent_options", "retain", "ssh"})
    | _RENT_KEYS
)


@dataclass(frozen=True, slots=True)
class _CubeRentProfile:
    """Rent profile fields compatible with ``VastSession`` without ``_Profile``."""

    name: str
    gpu: str
    image: str
    max_cost: float
    rent: RentOptions
    retain: bool = False
    ssh: bool = False
    ssh_public_key: str = ""

    def config(self) -> dict[str, Any]:
        """Return the normalized config persisted in item state for renewal."""
        return {
            "name": self.name,
            "gpu": self.gpu,
            "image": self.image,
            "max_cost": self.max_cost,
            "rent": asdict(self.rent),
            "retain": self.retain,
            "ssh": self.ssh,
        }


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


def _parse_flag_option(value: object, label: str) -> bool:
    """Validate one optional boolean profile flag."""
    if value is None:
        return False
    if not isinstance(value, bool):
        raise CubePermanentError(f"config.{label} должен быть булевым")
    return value


def _parse_profile(config: Mapping[str, Any]) -> _CubeRentProfile:
    """Validate the profile identity, rental parameters and opt-in flags."""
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
        retain=_parse_flag_option(_pick_field(nested, config, "retain"), "retain"),
        ssh=_parse_flag_option(_pick_field(nested, config, "ssh"), "ssh"),
    )


__all__ = [
    "_CONFIG_KEYS",
    "_CubeRentProfile",
    "_PROFILE_KEYS",
    "_build_rent",
    "_cost_option",
    "_int_option",
    "_parse_profile",
    "_parse_rent",
    "_pick_field",
]
