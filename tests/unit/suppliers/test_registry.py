"""Supplier registry contract: strict YAML, safe ids and broken entries."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
from tests.unit.common.supplier_helpers import (
    add_supplier,
    make_variant,
    supplier_payload,
    write_supplier_yaml,
)

from content_factory.exceptions.errors import SupplierError
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.suppliers.registry import (
    is_safe_supplier_id,
    parse_supplier_owner,
    require_supplier_id,
    supplier_id_from_owner,
    supplier_owner_id,
)
from content_factory.services.profiles.registry import index_profile
from content_factory.services.suppliers.registry import (
    get_supplier,
    list_suppliers,
)


def _stash_only(
    supplier_id: str,
    *,
    content_type: str = "video",
    step_id: str = "stash",
    config: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    stash_config = {"supplier_id": supplier_id, "type": content_type} if config is None else config
    return [{"id": step_id, "cube": "stash", "inputs": {}, "config": stash_config}]


def _invalid_cases() -> list[Any]:
    def payload(**overrides: Any) -> dict[str, Any]:
        return supplier_payload("feed", **overrides)

    return [
        "target: [\n",
        [1, 2],
        supplier_payload("feed", target=None),
        payload(target=0),
        payload(target=-1),
        payload(target=True),
        payload(target="5"),
        supplier_payload("feed", refill_at=None),
        payload(refill_at=-1),
        payload(refill_at=10),
        payload(refill_at=True),
        payload(description=123),
        payload(extra={"production": []}),
        payload(extra={"unknown": 1}),
        supplier_payload("feed", include_recipe=False),
        payload(recipe_extra={"unknown": 1}),
        payload(variants={}),
        payload(variants={"main": {"type": "video", "steps": []}}),
        payload(variants={"Bad": make_variant("feed")}),
        payload(
            variants={
                "main": {
                    "type": "video",
                    "steps": [
                        {"id": "llm_step", "cube": "llm", "inputs": {}, "config": {}},
                    ],
                }
            }
        ),
        payload(
            variants={
                "main": {
                    "type": "video",
                    "steps": _stash_only(
                        "feed",
                        config={"supplier_id": "other", "type": "video"},
                    ),
                }
            }
        ),
        payload(
            variants={
                "main": {
                    "type": "video",
                    "steps": _stash_only(
                        "feed",
                        config={"supplier_id": "feed", "type": "photo"},
                    ),
                }
            }
        ),
        payload(
            variants={
                "main": {
                    "type": "video",
                    "steps": [
                        {"id": "first", "cube": "no_such_cube", "inputs": {}, "config": {}},
                        *_stash_only("feed"),
                    ],
                }
            }
        ),
        payload(
            variants={
                "main": {
                    "type": "video",
                    "steps": [
                        {
                            "id": "first",
                            "cube": "llm",
                            "inputs": {"x": {"$step": "stash"}},
                            "config": {},
                        },
                        *_stash_only("feed"),
                    ],
                }
            }
        ),
        payload(
            variants={
                "main": {
                    "type": "video",
                    "steps": [
                        {
                            "id": "first",
                            "cube": "llm",
                            "inputs": {"x": {"$step": "other_step"}},
                            "config": {},
                        },
                        *_stash_only("feed"),
                    ],
                },
                "other": {
                    "type": "video",
                    "steps": [
                        {"id": "other_step", "cube": "llm", "inputs": {}, "config": {}},
                        *_stash_only("feed"),
                    ],
                },
            }
        ),
        payload(
            variants={
                "main": {
                    "type": "video",
                    "steps": [
                        {"id": "prep", "cube": "llm", "inputs": {}, "config": {}},
                        {
                            "id": "second",
                            "cube": "prompts",
                            "inputs": {},
                            "config": {"x": {"$step": "prep"}},
                        },
                        *_stash_only("feed"),
                    ],
                }
            }
        ),
        payload(
            variants={
                "main": {
                    "type": "video",
                    "steps": [
                        {
                            "id": "first",
                            "cube": "llm",
                            "inputs": {"x": {"$file": "../../secret.json"}},
                            "config": {},
                        },
                        *_stash_only("feed"),
                    ],
                }
            }
        ),
        payload(
            variants={
                "main": {
                    "type": "video",
                    "steps": [
                        {
                            "id": "first",
                            "cube": "llm",
                            "inputs": {"x": {"$file": "/etc/passwd"}},
                            "config": {},
                        },
                        *_stash_only("feed"),
                    ],
                }
            }
        ),
    ]


def test_get_supplier_loads_valid_yaml_in_declaration_order(tmp_path: Path) -> None:
    variants = {
        "video_main": make_variant("feed", content_type="video"),
        "photo_main": make_variant("feed", variant_id="photo_main", content_type="photo"),
    }
    directory = add_supplier(
        tmp_path,
        "feed",
        target=12,
        refill_at=4,
        description="fixture supplier",
        variants=variants,
    )

    supplier = get_supplier(tmp_path, "feed")

    assert supplier.id == "feed"
    assert supplier.directory == directory
    assert supplier.target == 12
    assert supplier.refill_at == 4
    assert supplier.description == "fixture supplier"
    assert list(supplier.variants) == ["video_main", "photo_main"]
    video = supplier.variants["video_main"]
    photo = supplier.variants["photo_main"]
    assert video.type.value == "video"
    assert photo.type.value == "photo"
    assert [step.id for step in video.steps] == ["llm_step", "local_step", "stash"]
    assert video.steps[-1].config == {"supplier_id": "feed", "type": "video"}
    assert photo.steps[-1].config == {"supplier_id": "feed", "type": "photo"}


def test_list_suppliers_skips_broken_entries_and_sorts_ids(tmp_path: Path) -> None:
    add_supplier(tmp_path, "beta")
    add_supplier(tmp_path, "alpha")
    write_supplier_yaml(tmp_path, "broken", {"target": 0, "refill_at": 0, "recipe": {}})
    write_supplier_yaml(tmp_path, "bad_yaml", "target: [\n")
    (tmp_path / "suppliers" / "loose.yaml").write_text("x: 1\n", encoding="utf-8")
    (tmp_path / "suppliers" / "link").symlink_to(
        tmp_path / "suppliers" / "alpha",
        target_is_directory=True,
    )

    suppliers = list_suppliers(tmp_path)

    assert [supplier.id for supplier in suppliers] == ["alpha", "beta"]


def test_list_suppliers_returns_empty_without_root_or_for_file_root(tmp_path: Path) -> None:
    assert list_suppliers(tmp_path) == ()

    root_file = tmp_path / "suppliers"
    root_file.write_text("not a directory", encoding="utf-8")

    assert list_suppliers(tmp_path) == ()


@pytest.mark.parametrize("payload", _invalid_cases())
def test_get_supplier_rejects_invalid_yaml_contracts(tmp_path: Path, payload: Any) -> None:
    write_supplier_yaml(tmp_path, "feed", payload)

    with pytest.raises(SupplierError):
        get_supplier(tmp_path, "feed")


def test_get_supplier_rejects_missing_supplier_and_missing_yaml(tmp_path: Path) -> None:
    with pytest.raises(SupplierError, match="не найден"):
        get_supplier(tmp_path, "missing")

    directory = tmp_path / "suppliers" / "empty"
    directory.mkdir(parents=True)

    with pytest.raises(SupplierError, match="supplier.yaml"):
        get_supplier(tmp_path, "empty")


def test_get_supplier_rejects_unsafe_ids(tmp_path: Path) -> None:
    for supplier_id in ("", "../feed", "Feed", "a/b", "a:b"):
        with pytest.raises(SupplierError):
            get_supplier(tmp_path, supplier_id)


def test_supplier_symlink_root_directory_and_yaml_are_rejected(tmp_path: Path) -> None:
    real = tmp_path / "real"
    add_supplier(real, "feed")

    linked_root = tmp_path / "linked-root"
    linked_root.mkdir()
    (linked_root / "suppliers").symlink_to(real / "suppliers", target_is_directory=True)
    with pytest.raises(SupplierError, match="symlink"):
        get_supplier(linked_root, "feed")
    assert list_suppliers(linked_root) == ()

    linked_dir = tmp_path / "linked-dir"
    (linked_dir / "suppliers").mkdir(parents=True)
    (linked_dir / "suppliers" / "feed").symlink_to(
        real / "suppliers" / "feed",
        target_is_directory=True,
    )
    with pytest.raises(SupplierError, match="symlink"):
        get_supplier(linked_dir, "feed")
    assert list_suppliers(linked_dir) == ()

    linked_yaml = tmp_path / "linked-yaml"
    directory = add_supplier(linked_yaml, "feed")
    outside_yaml = tmp_path / "outside.yaml"
    outside_yaml.write_text(
        (directory / "supplier.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (directory / "supplier.yaml").unlink()
    (directory / "supplier.yaml").symlink_to(outside_yaml)
    with pytest.raises(SupplierError, match="supplier.yaml"):
        get_supplier(linked_yaml, "feed")


def test_get_supplier_rejects_file_marker_symlink_outside_directory(tmp_path: Path) -> None:
    outside = tmp_path / "secret.json"
    outside.write_text('{"ok": true}', encoding="utf-8")
    directory = tmp_path / "suppliers" / "feed"
    directory.mkdir(parents=True)
    (directory / "link.json").symlink_to(outside)
    steps = [
        {
            "id": "first",
            "cube": "llm",
            "inputs": {"x": {"$file": "link.json"}},
            "config": {},
        },
        *_stash_only("feed"),
    ]
    payload = supplier_payload(
        "feed",
        variants={"main": {"type": "video", "steps": steps}},
    )
    write_supplier_yaml(tmp_path, "feed", payload)

    with pytest.raises(SupplierError, match="рецепт"):
        get_supplier(tmp_path, "feed")


@pytest.mark.parametrize("supplier_id", ["feed", "feed-1", "a", "0_a", "s1"])
def test_supplier_id_helpers_roundtrip_owner(supplier_id: str) -> None:
    assert is_safe_supplier_id(supplier_id)
    assert require_supplier_id(supplier_id) == supplier_id
    owner = supplier_owner_id(supplier_id)
    assert owner == f"supplier/{supplier_id}"
    assert owner.count("/") == 1
    assert ":" not in owner
    assert supplier_id_from_owner(owner) == supplier_id
    assert parse_supplier_owner(owner) == supplier_id


@pytest.mark.parametrize(
    "value",
    ["", "Feed", "../x", "a/b", "a:b", "-a", "_a", "a b", None, 1],
)
def test_invalid_supplier_ids_are_rejected(value: object) -> None:
    assert not is_safe_supplier_id(value)
    with pytest.raises(SupplierError):
        require_supplier_id(value)


@pytest.mark.parametrize(
    "owner",
    ["", "supplier/", "supplier/a/b", "dating/profile_1", "supplier:feed", "feed", None, 1],
)
def test_supplier_owner_parser_rejects_foreign_owners(owner: object) -> None:
    with pytest.raises(SupplierError):
        supplier_id_from_owner(owner)
    with pytest.raises(SupplierError):
        parse_supplier_owner(owner)


def test_supplier_category_is_reserved_for_profiles(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed")

    with pytest.raises(ProfileError):
        index_profile(tmp_path, "supplier/feed")


def test_default_variants_are_not_shared_between_payloads() -> None:
    first = supplier_payload("feed")
    second = supplier_payload("feed")
    first["recipe"]["variants"]["main"]["steps"].clear()

    assert second["recipe"]["variants"]["main"]["steps"]
    assert copy.deepcopy(second) == supplier_payload("feed")
