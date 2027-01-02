"""Loader and validator of the generation supplier data directory.

A supplier lives in ``data_dir/suppliers/<supplier_id>/`` and describes its
variants, server, deterministic checks, Clef QA, length jitter and ComfyUI
graph parameters in ``supplier.yaml`` plus JSON graphs. Missing server
overrides come from the global generator settings. The legacy ``target``,
``refill_at`` and ``steps`` keys are rejected: the goal, threshold and mode
live in the operational database, and the pipeline is a set of independent
flows, not a chain of steps.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from content_factory.config.settings import GeneratorSettings
from content_factory.constants import SUPPLIERS_DIR
from content_factory.exceptions.errors import SupplierError
from content_factory.schemas.suppliers.registry import require_supplier_id
from content_factory.utils.filesystem import read_yaml_mapping

SUPPLIER_FILENAME = "supplier.yaml"
KEY_PLACEHOLDER = "{key}"
"""Placeholder replaced by the key id of one video in graph file names."""

DEFAULT_JITTER_MIN = 108
DEFAULT_JITTER_MAX = 132
DEFAULT_QA_FRAMES = 12
DEFAULT_MAX_COST_PER_HOUR = 1.0
DEFAULT_MAX_INET_COST_PER_GB = 0.004
DEFAULT_INET_DOWN = 500
DEFAULT_SERVER_READY_TIMEOUT = 3600
DEFAULT_COMFY_HEALTH_TIMEOUT = 300
DEFAULT_COLD_START_TIMEOUT = 900
DEFAULT_VIDEO_TIMEOUT = 600
DEFAULT_IMAGE_GB = 8.0
DEFAULT_VIDEO_GB = 0.005
DEFAULT_AVG_VIDEO_MIN = 5.0

_AUDIO_CHECKS = frozenset({"forbidden", "required"})
_TOP_LEVEL_KEYS = frozenset(
    {"description", "variants", "server", "checks", "qa", "jitter", "comfy"}
)
_VARIANT_KEYS = frozenset({"prompt_key", "prompt", "graph"})
_SERVER_KEYS = frozenset(
    {
        "gpus",
        "image",
        "max_cost_per_hour",
        "max_inet_cost_per_gb",
        "inet_down",
        "server_ready_timeout",
        "comfy_health_timeout",
        "cold_start_timeout",
        "video_timeout",
        "image_gb",
        "video_gb",
        "avg_video_min",
    }
)
_CHECKS_KEYS = frozenset(
    {
        "width",
        "height",
        "fps",
        "duration_seconds",
        "duration_tolerance",
        "min_bytes",
        "audio",
    }
)
_QA_KEYS = frozenset({"questions", "thresholds", "frames"})
_JITTER_KEYS = frozenset({"length_min", "length_max"})
_COMFY_KEYS = frozenset({"encode_graph", "prompt_node", "seed_node", "output_node", "length_node"})


@dataclass(frozen=True, slots=True)
class SupplierGraph:
    """One parsed ComfyUI graph of a supplier."""

    name: str
    path: Path
    document: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class SupplierVariant:
    """One video variant with its prompt and sample graph."""

    id: str
    prompt_key: str
    prompt: str
    graph: SupplierGraph


@dataclass(frozen=True, slots=True)
class SupplierServer:
    """Allowed GPUs, image and server overrides of a supplier."""

    gpus: tuple[str, ...]
    image: str
    max_cost_per_hour: float
    max_inet_cost_per_gb: float
    inet_down: int
    server_ready_timeout: int
    comfy_health_timeout: int
    cold_start_timeout: int
    video_timeout: int
    image_gb: float
    video_gb: float
    avg_video_min: float


@dataclass(frozen=True, slots=True)
class SupplierChecks:
    """Deterministic video checks of a supplier."""

    width: int
    height: int
    fps: int
    duration_seconds: float
    duration_tolerance: float
    min_bytes: int
    audio: str | None

    @property
    def min_duration(self) -> float:
        """Return the shortest allowed duration."""
        return self.duration_seconds - self.duration_tolerance

    @property
    def max_duration(self) -> float:
        """Return the longest allowed duration."""
        return self.duration_seconds + self.duration_tolerance


@dataclass(frozen=True, slots=True)
class SupplierQuestion:
    """One Clef question of a supplier."""

    kind: str
    instructions: str


@dataclass(frozen=True, slots=True)
class SupplierQA:
    """Clef questions, thresholds and frame count of a supplier."""

    questions: Mapping[str, SupplierQuestion]
    thresholds: Mapping[str, float]
    frames: int


@dataclass(frozen=True, slots=True)
class SupplierJitter:
    """Allowed range of the random video length in frames."""

    length_min: int
    length_max: int


@dataclass(frozen=True, slots=True)
class SupplierComfy:
    """ComfyUI nodes and the encode graph shared by all variants."""

    encode_graph: SupplierGraph
    prompt_node: str
    seed_node: str
    output_node: str
    length_node: str


@dataclass(frozen=True, slots=True)
class SupplierData:
    """Validated generation data of one supplier."""

    supplier_id: str
    directory: Path
    description: str | None
    variants: tuple[SupplierVariant, ...]
    server: SupplierServer
    checks: SupplierChecks
    qa: SupplierQA
    jitter: SupplierJitter
    comfy: SupplierComfy


@dataclass(frozen=True, slots=True)
class _Defaults:
    """Global generator defaults used for missing server overrides."""

    max_cost_per_hour: float = DEFAULT_MAX_COST_PER_HOUR
    max_inet_cost_per_gb: float = DEFAULT_MAX_INET_COST_PER_GB
    inet_down: int = DEFAULT_INET_DOWN
    server_ready_timeout: int = DEFAULT_SERVER_READY_TIMEOUT
    comfy_health_timeout: int = DEFAULT_COMFY_HEALTH_TIMEOUT
    cold_start_timeout: int = DEFAULT_COLD_START_TIMEOUT
    video_timeout: int = DEFAULT_VIDEO_TIMEOUT
    image_gb: float = DEFAULT_IMAGE_GB
    video_gb: float = DEFAULT_VIDEO_GB
    avg_video_min: float = DEFAULT_AVG_VIDEO_MIN

    @classmethod
    def from_settings(cls, settings: GeneratorSettings | None) -> _Defaults:
        """Build defaults from the global settings, keeping agreed fallbacks."""
        if settings is None:
            return cls()
        return cls(
            max_cost_per_hour=_float_setting(
                settings, "max_cost_per_hour", DEFAULT_MAX_COST_PER_HOUR
            ),
            max_inet_cost_per_gb=_float_setting(
                settings, "max_inet_cost_per_gb", DEFAULT_MAX_INET_COST_PER_GB
            ),
            inet_down=_int_setting(settings, "inet_down", DEFAULT_INET_DOWN),
            server_ready_timeout=_int_setting(
                settings, "server_ready_timeout", DEFAULT_SERVER_READY_TIMEOUT
            ),
            comfy_health_timeout=_int_setting(
                settings, "comfy_health_timeout", DEFAULT_COMFY_HEALTH_TIMEOUT
            ),
            cold_start_timeout=_int_setting(
                settings, "cold_start_timeout", DEFAULT_COLD_START_TIMEOUT
            ),
            video_timeout=_int_setting(settings, "video_timeout", DEFAULT_VIDEO_TIMEOUT),
            image_gb=_float_setting(settings, "image_gb", DEFAULT_IMAGE_GB),
            video_gb=_float_setting(settings, "video_gb", DEFAULT_VIDEO_GB),
            avg_video_min=_float_setting(settings, "avg_video_min", DEFAULT_AVG_VIDEO_MIN),
        )


def load_supplier_data(
    data_dir: Path,
    supplier_id: str,
    *,
    settings: GeneratorSettings | None = None,
) -> SupplierData:
    """Read and validate generation data of one supplier.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        supplier_id: Safe supplier id ``[a-z0-9][a-z0-9_-]*``.
        settings: Global generator settings used for missing server overrides.

    Returns:
        Validated supplier data with its parsed graphs.

    Raises:
        SupplierError: The id is unsafe, the directory or a file escapes the
            supplier root, the YAML or JSON is malformed, a legacy key is
            present, or any value violates the supplier contract.
    """
    sid = require_supplier_id(supplier_id)
    directory = _supplier_directory(data_dir, sid)
    raw = _read_yaml(directory / SUPPLIER_FILENAME, sid)
    _reject_unknown(raw, _TOP_LEVEL_KEYS, f"поставщик {sid}")
    defaults = _Defaults.from_settings(settings)
    description = _optional_text(raw.get("description"), "description")
    server = _read_server(_mapping(raw.get("server"), "server"), defaults)
    checks = _read_checks(_mapping(raw.get("checks"), "checks"))
    qa = _read_qa(_mapping(raw.get("qa"), "qa"))
    jitter = _read_jitter(_mapping(raw.get("jitter"), "jitter"))
    variants = _read_variants(_mapping(raw.get("variants"), "variants"), directory)
    comfy = _read_comfy(_mapping(raw.get("comfy"), "comfy"), directory, variants)
    return SupplierData(
        supplier_id=sid,
        directory=directory,
        description=description,
        variants=variants,
        server=server,
        checks=checks,
        qa=qa,
        jitter=jitter,
        comfy=comfy,
    )


def _supplier_directory(data_dir: Path, supplier_id: str) -> Path:
    """Return the safe directory of a supplier or reject it."""
    root_path = data_dir / SUPPLIERS_DIR
    if root_path.is_symlink():
        raise SupplierError(f"каталог поставщиков не может быть symlink: {root_path}")
    root = root_path.resolve()
    directory = root_path / supplier_id
    if directory.is_symlink():
        raise SupplierError(f"каталог поставщика не может быть symlink: {directory}")
    if not directory.is_dir():
        raise SupplierError(f"поставщик не найден: {supplier_id}")
    resolved = directory.resolve()
    if resolved.parent != root or resolved.name != supplier_id:
        raise SupplierError(f"каталог поставщика выходит за {root_path}: {directory}")
    return directory


def _read_yaml(path: Path, supplier_id: str) -> Mapping[str, Any]:
    """Read the supplier YAML as a mapping."""
    if path.is_symlink() or not path.is_file():
        raise SupplierError(f"у поставщика {supplier_id} нет файла {SUPPLIER_FILENAME}")
    if path.resolve().parent != path.parent.resolve():
        raise SupplierError(f"файл {SUPPLIER_FILENAME} выходит за каталог поставщика")
    try:
        return read_yaml_mapping(path, SUPPLIER_FILENAME)
    except ValueError as ex:
        raise SupplierError(str(ex)) from ex


def _read_server(data: Mapping[str, Any], defaults: _Defaults) -> SupplierServer:
    """Validate the server block and apply global defaults."""
    _reject_unknown(data, _SERVER_KEYS, "server")
    return SupplierServer(
        gpus=_string_list(data.get("gpus"), "server.gpus"),
        image=_text(data.get("image"), "server.image"),
        max_cost_per_hour=_override_float(data, "max_cost_per_hour", defaults.max_cost_per_hour),
        max_inet_cost_per_gb=_override_float(
            data, "max_inet_cost_per_gb", defaults.max_inet_cost_per_gb
        ),
        inet_down=_override_int(data, "inet_down", defaults.inet_down),
        server_ready_timeout=_override_int(
            data, "server_ready_timeout", defaults.server_ready_timeout
        ),
        comfy_health_timeout=_override_int(
            data, "comfy_health_timeout", defaults.comfy_health_timeout
        ),
        cold_start_timeout=_override_int(data, "cold_start_timeout", defaults.cold_start_timeout),
        video_timeout=_override_int(data, "video_timeout", defaults.video_timeout),
        image_gb=_override_float(data, "image_gb", defaults.image_gb),
        video_gb=_override_float(data, "video_gb", defaults.video_gb),
        avg_video_min=_override_float(data, "avg_video_min", defaults.avg_video_min),
    )


def _read_checks(data: Mapping[str, Any]) -> SupplierChecks:
    """Validate the deterministic checks block."""
    _reject_unknown(data, _CHECKS_KEYS, "checks")
    duration = _positive_float(data.get("duration_seconds"), "checks.duration_seconds")
    tolerance = _non_negative_float(data.get("duration_tolerance"), "checks.duration_tolerance")
    if tolerance >= duration:
        raise SupplierError("checks.duration_tolerance должен быть меньше длительности")
    audio = data.get("audio")
    if audio is not None and audio not in _AUDIO_CHECKS:
        raise SupplierError(f"checks.audio: неизвестная проверка звука {audio!r}")
    return SupplierChecks(
        width=_positive_int(data.get("width"), "checks.width"),
        height=_positive_int(data.get("height"), "checks.height"),
        fps=_positive_int(data.get("fps"), "checks.fps"),
        duration_seconds=duration,
        duration_tolerance=tolerance,
        min_bytes=_positive_int(data.get("min_bytes"), "checks.min_bytes"),
        audio=audio,
    )


def _read_qa(data: Mapping[str, Any]) -> SupplierQA:
    """Validate Clef questions, thresholds and the frame count."""
    _reject_unknown(data, _QA_KEYS, "qa")
    raw_questions = _mapping(data.get("questions"), "qa.questions")
    if not raw_questions:
        raise SupplierError("qa.questions не может быть пустым")
    questions: dict[str, SupplierQuestion] = {}
    for key, value in raw_questions.items():
        if not isinstance(key, str) or not key:
            raise SupplierError("qa.questions: идентификатор вопроса должен быть строкой")
        entry = _mapping(value, f"qa.questions.{key}")
        _reject_unknown(entry, frozenset({"type", "instructions"}), f"qa.questions.{key}")
        questions[key] = SupplierQuestion(
            kind=_text(entry.get("type"), f"qa.questions.{key}.type"),
            instructions=_text(entry.get("instructions"), f"qa.questions.{key}.instructions"),
        )
    raw_thresholds = _mapping(data.get("thresholds"), "qa.thresholds")
    thresholds: dict[str, float] = {}
    for key, value in raw_thresholds.items():
        if key not in questions:
            raise SupplierError(f"qa.thresholds: нет вопроса {key}")
        thresholds[key] = _probability(value, f"qa.thresholds.{key}")
    missing = sorted(set(questions) - set(thresholds))
    if missing:
        raise SupplierError(f"qa.thresholds: нет порогов {', '.join(missing)}")
    frames = data.get("frames", DEFAULT_QA_FRAMES)
    return SupplierQA(
        questions=questions,
        thresholds=thresholds,
        frames=_positive_int(frames, "qa.frames"),
    )


def _read_jitter(data: Mapping[str, Any]) -> SupplierJitter:
    """Validate the length jitter range inside the agreed 108..132 frames."""
    _reject_unknown(data, _JITTER_KEYS, "jitter")
    length_min = _positive_int(data.get("length_min", DEFAULT_JITTER_MIN), "jitter.length_min")
    length_max = _positive_int(data.get("length_max", DEFAULT_JITTER_MAX), "jitter.length_max")
    if not DEFAULT_JITTER_MIN <= length_min <= length_max <= DEFAULT_JITTER_MAX:
        raise SupplierError(
            "jitter: диапазон длины должен лежать в "
            f"{DEFAULT_JITTER_MIN}..{DEFAULT_JITTER_MAX} кадрах"
        )
    return SupplierJitter(length_min=length_min, length_max=length_max)


def _read_variants(data: Mapping[str, Any], directory: Path) -> tuple[SupplierVariant, ...]:
    """Validate every variant and load its sample graph."""
    if not data:
        raise SupplierError("variants не может быть пустым")
    variants: list[SupplierVariant] = []
    for variant_id, value in data.items():
        if not isinstance(variant_id, str) or not variant_id:
            raise SupplierError("variants: идентификатор варианта должен быть строкой")
        entry = _mapping(value, f"variants.{variant_id}")
        _reject_unknown(entry, _VARIANT_KEYS, f"variants.{variant_id}")
        variants.append(
            SupplierVariant(
                id=variant_id,
                prompt_key=_text(entry.get("prompt_key"), f"variants.{variant_id}.prompt_key"),
                prompt=_text(entry.get("prompt"), f"variants.{variant_id}.prompt"),
                graph=_load_graph(
                    directory,
                    _text(entry.get("graph"), f"variants.{variant_id}.graph"),
                ),
            )
        )
    return tuple(variants)


def _read_comfy(
    data: Mapping[str, Any],
    directory: Path,
    variants: tuple[SupplierVariant, ...],
) -> SupplierComfy:
    """Validate the ComfyUI block and its node references."""
    _reject_unknown(data, _COMFY_KEYS, "comfy")
    encode_graph = _load_graph(directory, _text(data.get("encode_graph"), "comfy.encode_graph"))
    prompt_node = _text(data.get("prompt_node"), "comfy.prompt_node")
    length_node = _text(data.get("length_node"), "comfy.length_node")
    seed_node = _text(data.get("seed_node"), "comfy.seed_node")
    output_node = _text(data.get("output_node"), "comfy.output_node")
    _require_node(encode_graph, prompt_node, "comfy.prompt_node")
    _require_node(encode_graph, length_node, "comfy.length_node")
    for variant in variants:
        _require_node(variant.graph, seed_node, "comfy.seed_node")
        _require_node(variant.graph, output_node, "comfy.output_node")
    return SupplierComfy(
        encode_graph=encode_graph,
        prompt_node=prompt_node,
        seed_node=seed_node,
        output_node=output_node,
        length_node=length_node,
    )


def _load_graph(directory: Path, name: str) -> SupplierGraph:
    """Load one JSON graph and validate its names and node classes."""
    if Path(name).name != name or not name.endswith(".json"):
        raise SupplierError(f"имя графа должно быть файлом .json в каталоге поставщика: {name}")
    path = directory / name
    if path.is_symlink():
        raise SupplierError(f"граф не может быть symlink: {path}")
    resolved = path.resolve()
    if resolved.parent != directory.resolve() or not resolved.is_file():
        raise SupplierError(f"граф не найден в каталоге поставщика: {name}")
    try:
        document: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as ex:
        raise SupplierError(f"не удалось прочитать граф {name}: {ex}") from ex
    if not isinstance(document, dict):
        raise SupplierError(f"граф {name} должен быть JSON-объектом")
    _validate_graph(document, name)
    return SupplierGraph(name=name, path=path, document=document)


def _validate_graph(document: Mapping[str, Any], name: str) -> None:
    """Reject upscaling and output names shared between parallel videos."""
    for node_id, node in document.items():
        if not isinstance(node_id, str) or not isinstance(node, Mapping):
            raise SupplierError(f"граф {name}: узел {node_id!r} должен быть объектом")
        if node.get("class_type") == "ImageScale":
            raise SupplierError(f"граф {name}: узел ImageScale запрещён")
        inputs = node.get("inputs")
        if inputs is None:
            continue
        if not isinstance(inputs, Mapping):
            raise SupplierError(f"граф {name}: inputs узла {node_id} должен быть объектом")
        prefix = inputs.get("filename_prefix")
        if prefix is not None and (not isinstance(prefix, str) or KEY_PLACEHOLDER not in prefix):
            raise SupplierError(
                f"граф {name}: имя выхода узла {node_id} должно содержать {KEY_PLACEHOLDER}"
            )
        for key in ("conditioning_name", "latent"):
            reference = inputs.get(key)
            if reference is not None and (
                not isinstance(reference, str) or KEY_PLACEHOLDER not in reference
            ):
                raise SupplierError(
                    f"граф {name}: {key} узла {node_id} должен содержать {KEY_PLACEHOLDER}"
                )


def _require_node(graph: SupplierGraph, node: str, field: str) -> None:
    """Reject a node reference that the graph does not contain."""
    if node not in graph.document:
        raise SupplierError(f"{field}: в графе {graph.name} нет узла {node}")


def _reject_unknown(data: Mapping[str, Any], allowed: frozenset[str], where: str) -> None:
    """Reject keys outside the supplier contract, including legacy ones."""
    extra = sorted(str(key) for key in data if key not in allowed)
    if extra:
        raise SupplierError(f"{where}: лишние ключи {', '.join(extra)}")


def _mapping(value: Any, field: str) -> Mapping[str, Any]:
    """Require a mapping value."""
    if not isinstance(value, Mapping):
        raise SupplierError(f"{field} должен быть объектом")
    return value


def _text(value: Any, field: str) -> str:
    """Require a non-empty string."""
    if not isinstance(value, str) or not value.strip():
        raise SupplierError(f"{field} должен быть непустой строкой")
    return value.strip()


def _optional_text(value: Any, field: str) -> str | None:
    """Read an optional non-empty string."""
    return None if value is None else _text(value, field)


def _string_list(value: Any, field: str) -> tuple[str, ...]:
    """Require a non-empty list of non-empty strings."""
    if not isinstance(value, list) or not value:
        raise SupplierError(f"{field} должен быть непустым списком")
    return tuple(_text(item, f"{field}[]") for item in value)


def _positive_int(value: Any, field: str) -> int:
    """Require a positive integer that is not a bool."""
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise SupplierError(f"{field} должен быть положительным целым")
    return value


def _positive_float(value: Any, field: str) -> float:
    """Require a positive number that is not a bool."""
    if not isinstance(value, int | float) or isinstance(value, bool) or value <= 0:
        raise SupplierError(f"{field} должен быть положительным числом")
    return float(value)


def _non_negative_float(value: Any, field: str) -> float:
    """Require a non-negative number that is not a bool."""
    if not isinstance(value, int | float) or isinstance(value, bool) or value < 0:
        raise SupplierError(f"{field} должен быть неотрицательным числом")
    return float(value)


def _probability(value: Any, field: str) -> float:
    """Require a threshold in the closed 0..1 range."""
    number = _non_negative_float(value, field)
    if number > 1:
        raise SupplierError(f"{field} должен быть в диапазоне 0..1")
    return number


def _override_float(data: Mapping[str, Any], key: str, default: float) -> float:
    """Read an optional positive float override or return the default."""
    return default if key not in data else _positive_float(data[key], f"server.{key}")


def _override_int(data: Mapping[str, Any], key: str, default: int) -> int:
    """Read an optional positive integer override or return the default."""
    return default if key not in data else _positive_int(data[key], f"server.{key}")


def _float_setting(settings: GeneratorSettings, name: str, default: float) -> float:
    """Read a float global setting, falling back to the agreed default."""
    value: Any = getattr(settings, name, default)
    return default if value is None else float(value)


def _int_setting(settings: GeneratorSettings, name: str, default: int) -> int:
    """Read an integer global setting, falling back to the agreed default."""
    value: Any = getattr(settings, name, default)
    return default if value is None else int(value)


__all__ = [
    "DEFAULT_AVG_VIDEO_MIN",
    "DEFAULT_COLD_START_TIMEOUT",
    "DEFAULT_COMFY_HEALTH_TIMEOUT",
    "DEFAULT_IMAGE_GB",
    "DEFAULT_INET_DOWN",
    "DEFAULT_JITTER_MAX",
    "DEFAULT_JITTER_MIN",
    "DEFAULT_MAX_COST_PER_HOUR",
    "DEFAULT_MAX_INET_COST_PER_GB",
    "DEFAULT_QA_FRAMES",
    "DEFAULT_SERVER_READY_TIMEOUT",
    "DEFAULT_VIDEO_GB",
    "DEFAULT_VIDEO_TIMEOUT",
    "KEY_PLACEHOLDER",
    "SUPPLIER_FILENAME",
    "SupplierChecks",
    "SupplierComfy",
    "SupplierData",
    "SupplierGraph",
    "SupplierJitter",
    "SupplierQA",
    "SupplierQuestion",
    "SupplierServer",
    "SupplierVariant",
    "load_supplier_data",
]
