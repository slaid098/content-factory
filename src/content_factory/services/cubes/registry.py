"""Registry of the named cubes available to a cube pipeline."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from content_factory.exceptions.cubes import CubeError
from content_factory.schemas.cubes.contract import Cube
from content_factory.services.cubes.background import BackgroundCube
from content_factory.services.cubes.check import CheckCube
from content_factory.services.cubes.claim import ClaimCube
from content_factory.services.cubes.clef import ClefCube
from content_factory.services.cubes.comfy import ComfyCube
from content_factory.services.cubes.download import DownloadCube
from content_factory.services.cubes.llm import LlmCube
from content_factory.services.cubes.overlay import OverlayCube
from content_factory.services.cubes.patch import PatchCube
from content_factory.services.cubes.procedural_video import ProceduralVideoCube
from content_factory.services.cubes.prompts import PromptsCube
from content_factory.services.cubes.publish import PublishCube
from content_factory.services.cubes.raw_pool import StashCube
from content_factory.services.cubes.server import ServerCube
from content_factory.services.cubes.sidecar import SidecarCube
from content_factory.services.cubes.texts import TextsCube
from content_factory.services.cubes.uniq import UniqCube
from content_factory.services.cubes.uniq_qc import UniqQcCube

_PROMPTS_CUBE = "prompts"
_PATCH_CUBE = "patch"
_CLEF_CUBE = "clef"
_LLM_CUBE = "llm"
_SERVER_CUBE = "server"
_COMFY_CUBE = "comfy"
_DOWNLOAD_CUBE = "download"
_CHECK_CUBE = "check"
_OVERLAY_CUBE = "overlay"
_SIDECAR_CUBE = "sidecar"
_TEXTS_CUBE = "texts"
_PUBLISH_CUBE = "publish"
_STASH_CUBE = "stash"
_CLAIM_CUBE = "claim"
_BACKGROUND_CUBE = "background"
_PROCEDURAL_VIDEO_CUBE = "procedural_video"
_UNIQ_CUBE = "uniq"
_UNIQ_QC_CUBE = "uniq_qc"

_CubeFactory = Callable[[], Cube]


def _prompts() -> Cube:
    """Build the pure local prompts cube."""
    return PromptsCube()


def _patch() -> Cube:
    """Build the pure local patch cube."""
    return PatchCube()


def _clef() -> Cube:
    """Build the universal Clef check cube."""
    return ClefCube()


def _llm() -> Cube:
    """Build the universal LLM cube."""
    return LlmCube()


def _server() -> Cube:
    """Build the generator server rental cube."""
    return ServerCube()


def _comfy() -> Cube:
    """Build the generator ComfyUI graph stages cube."""
    return ComfyCube()


def _download() -> Cube:
    """Build the generator output download cube."""
    return DownloadCube()


def _check() -> Cube:
    """Build the local media check cube."""
    return CheckCube()


def _overlay() -> Cube:
    """Build the local media overlay cube."""
    return OverlayCube()


def _sidecar() -> Cube:
    """Build the local JSON sidecar cube."""
    return SidecarCube()


def _texts() -> Cube:
    """Build the rotating text bank cube."""
    return TextsCube()


def _publish() -> Cube:
    """Build the local stock publish cube."""
    return PublishCube()


def _stash() -> Cube:
    """Build the local raw pool stash cube."""
    return StashCube()


def _claim() -> Cube:
    """Build the local raw pool claim cube."""
    return ClaimCube()


def _background() -> Cube:
    """Build the local procedural background cube."""
    return BackgroundCube()


def _procedural_video() -> Cube:
    """Build the local procedural video master cube."""
    return ProceduralVideoCube()


def _uniq() -> Cube:
    """Build the local uniqueization engine cube."""
    return UniqCube()


def _uniq_qc() -> Cube:
    """Build the local uniqueization acceptance cube."""
    return UniqQcCube()


_BUILTINS: Mapping[str, _CubeFactory] = {
    _PROMPTS_CUBE: _prompts,
    _PATCH_CUBE: _patch,
    _CLEF_CUBE: _clef,
    _LLM_CUBE: _llm,
    _SERVER_CUBE: _server,
    _COMFY_CUBE: _comfy,
    _DOWNLOAD_CUBE: _download,
    _CHECK_CUBE: _check,
    _OVERLAY_CUBE: _overlay,
    _SIDECAR_CUBE: _sidecar,
    _TEXTS_CUBE: _texts,
    _PUBLISH_CUBE: _publish,
    _STASH_CUBE: _stash,
    _CLAIM_CUBE: _claim,
    _BACKGROUND_CUBE: _background,
    _PROCEDURAL_VIDEO_CUBE: _procedural_video,
    _UNIQ_CUBE: _uniq,
    _UNIQ_QC_CUBE: _uniq_qc,
}


class CubeRegistry:
    """Named cube factories with a resettable store for tests."""

    def __init__(self, factories: Mapping[str, _CubeFactory] | None = None) -> None:
        """Start with *factories*, or an empty registry when none are given."""
        self._factories: dict[str, _CubeFactory] = dict(factories or {})

    def register(self, name: str, factory: _CubeFactory) -> None:
        """Register or replace the factory of *name*.

        Args:
            name: Cube name; surrounding whitespace is trimmed.
            factory: Zero-argument factory of a cube instance.

        Raises:
            CubeError: The name is empty.
        """
        clean = name.strip()
        if not clean:
            raise CubeError("пустое имя кубика")
        self._factories[clean] = factory

    def resolve(self, name: str) -> Cube:
        """Build the cube registered under *name*.

        Raises:
            CubeError: No registration has that name.
        """
        try:
            factory = self._factories[name]
        except KeyError as ex:
            allowed = ", ".join(sorted(self._factories)) or "нет"
            raise CubeError(f"неизвестный кубик {name!r}: допустимы {allowed}") from ex
        return factory()

    def available(self) -> tuple[str, ...]:
        """Return the registered names in a stable order."""
        return tuple(sorted(self._factories))

    def reset(self) -> None:
        """Drop every registration, including test injections."""
        self._factories.clear()


_DEFAULT = CubeRegistry(_BUILTINS)


def default_registry() -> CubeRegistry:
    """Return the process registry with the built-in cubes."""
    return _DEFAULT


def register(name: str, factory: _CubeFactory) -> None:
    """Register or replace the factory of *name* in the process registry."""
    _DEFAULT.register(name, factory)


def resolve(name: str) -> Cube:
    """Build the cube registered under *name* in the process registry."""
    return _DEFAULT.resolve(name)


def available() -> tuple[str, ...]:
    """Return the process cube names in a stable order."""
    return _DEFAULT.available()


def reset() -> None:
    """Restore the process registry to the built-in cubes."""
    _DEFAULT.reset()
    _DEFAULT._factories.update(_BUILTINS)
