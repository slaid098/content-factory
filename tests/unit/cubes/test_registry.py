"""Cube registry semantics and built-in cubes."""

from __future__ import annotations

import pytest

from content_factory.exceptions.cubes import CubeError
from content_factory.schemas.cubes.contract import Cube, CubePassport, WorkType
from content_factory.services.cubes import (
    CubeRegistry,
    available,
    default_registry,
    register,
    reset,
    resolve,
)


class _FakeCube:
    """Minimal cube exposed by registry tests."""

    def __init__(self, name: str) -> None:
        """Remember the name reported by the passport."""
        self._name = name

    @property
    def passport(self) -> CubePassport:
        """Return the fake passport."""
        return CubePassport(name=self._name, work_type=WorkType.LOCAL, description="fake")

    def run(self, items, config, *, context):  # type: ignore[no-untyped-def]
        """The registry test never executes the fake cube."""
        raise AssertionError("unused")


def test_builtins_are_available_in_sorted_order() -> None:
    """Process registry starts with all built-in cubes."""
    assert available() == (
        "background",
        "check",
        "claim",
        "clef",
        "comfy",
        "download",
        "llm",
        "overlay",
        "patch",
        "procedural_video",
        "prompts",
        "publish",
        "server",
        "sidecar",
        "stash",
        "texts",
        "uniq",
        "uniq_qc",
    )
    assert resolve("prompts").passport.work_type is WorkType.LOCAL
    assert resolve("patch").passport.name == "patch"
    assert resolve("clef").passport.name == "clef"
    assert resolve("clef").passport.work_type is WorkType.LLM
    assert resolve("llm").passport.name == "llm"
    assert resolve("llm").passport.work_type is WorkType.LLM
    assert resolve("texts").passport.name == "texts"
    assert resolve("texts").passport.work_type is WorkType.LLM
    assert resolve("server").passport.work_type is WorkType.GENERATE
    assert resolve("comfy").passport.work_type is WorkType.GENERATE
    assert resolve("download").passport.work_type is WorkType.GENERATE
    for name in (
        "background",
        "check",
        "overlay",
        "procedural_video",
        "sidecar",
        "publish",
        "stash",
        "claim",
        "uniq",
        "uniq_qc",
    ):
        assert resolve(name).passport.name == name
        assert resolve(name).passport.work_type is WorkType.LOCAL


def test_local_registry_injection_register_replace_and_resolve() -> None:
    """A local registry trims names, replaces factories and builds fresh cubes."""

    def factory_a() -> _FakeCube:
        return _FakeCube("a")

    def factory_b() -> _FakeCube:
        return _FakeCube("b")

    registry = CubeRegistry({"a": factory_a})
    registry.register(" custom ", factory_a)
    registry.register("a", factory_b)
    assert registry.available() == ("a", "custom")
    cube: Cube = registry.resolve("a")
    assert cube.passport.name == "b"
    assert registry.resolve("a") is not cube


def test_register_rejects_empty_name() -> None:
    """Blank names are rejected by register."""
    registry = CubeRegistry()
    with pytest.raises(CubeError):
        registry.register("   ", lambda: _FakeCube("x"))


def test_resolve_rejects_empty_and_unknown_names() -> None:
    """Unknown and blank names are reported as cube errors."""
    registry = CubeRegistry()
    with pytest.raises(CubeError):
        registry.resolve("")
    with pytest.raises(CubeError):
        registry.resolve("missing")


def test_instance_reset_clears_registry() -> None:
    """Instance reset drops every registration."""
    registry = CubeRegistry({"x": lambda: _FakeCube("x")})
    registry.reset()
    assert registry.available() == ()
    with pytest.raises(CubeError):
        registry.resolve("x")


def test_global_register_and_reset_restore_builtins() -> None:
    """Global injections do not replace builtins after reset."""
    register("extra", lambda: _FakeCube("extra"))
    assert "extra" in available()
    assert default_registry().resolve("extra").passport.name == "extra"
    reset()
    assert available() == (
        "background",
        "check",
        "claim",
        "clef",
        "comfy",
        "download",
        "llm",
        "overlay",
        "patch",
        "procedural_video",
        "prompts",
        "publish",
        "server",
        "sidecar",
        "stash",
        "texts",
        "uniq",
        "uniq_qc",
    )
    with pytest.raises(CubeError):
        resolve("extra")
