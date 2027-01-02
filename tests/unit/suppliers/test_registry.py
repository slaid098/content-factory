"""Supplier registry contract: safe ids, description and broken entries."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.unit.common.supplier_helpers import add_supplier, write_supplier_yaml

from content_factory.exceptions.errors import SupplierError
from content_factory.schemas.suppliers.registry import (
    is_safe_supplier_id,
    parse_supplier_owner,
    require_supplier_id,
    supplier_id_from_owner,
    supplier_owner_id,
)
from content_factory.services.suppliers.registry import (
    get_supplier,
    list_suppliers,
)


def test_get_supplier_reads_identity_and_description(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed", description="Тестовый поставщик")

    supplier = get_supplier(tmp_path, "feed")

    assert supplier.id == "feed"
    assert supplier.description == "Тестовый поставщик"
    assert supplier.directory == tmp_path / "suppliers" / "feed"


def test_get_supplier_accepts_generation_keys_of_supplier_data(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed", target=10, refill_at=2)

    supplier = get_supplier(tmp_path, "feed")

    assert supplier.id == "feed"
    assert supplier.description is None


def test_get_supplier_rejects_a_non_mapping_yaml(tmp_path: Path) -> None:
    write_supplier_yaml(tmp_path, "feed", "- just\n- a list\n")

    with pytest.raises(SupplierError):
        get_supplier(tmp_path, "feed")


def test_get_supplier_rejects_a_non_string_description(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed", extra={"description": 123})

    with pytest.raises(SupplierError):
        get_supplier(tmp_path, "feed")


def test_get_supplier_rejects_missing_directory_and_file(tmp_path: Path) -> None:
    with pytest.raises(SupplierError):
        get_supplier(tmp_path, "feed")

    (tmp_path / "suppliers" / "feed").mkdir(parents=True)
    with pytest.raises(SupplierError):
        get_supplier(tmp_path, "feed")


def test_get_supplier_rejects_a_symlink_directory(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "supplier.yaml").write_text("description: x\n", encoding="utf-8")
    root = tmp_path / "suppliers"
    root.mkdir()
    (root / "feed").symlink_to(outside, target_is_directory=True)

    with pytest.raises(SupplierError):
        get_supplier(tmp_path, "feed")


def test_list_suppliers_skips_broken_directories(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed", description="Целый")
    add_supplier(tmp_path, "broken")
    (tmp_path / "suppliers" / "broken" / "supplier.yaml").write_text(
        "not a mapping\n",
        encoding="utf-8",
    )

    suppliers = list_suppliers(tmp_path)

    assert [supplier.id for supplier in suppliers] == ["feed"]


def test_list_suppliers_is_empty_without_a_root(tmp_path: Path) -> None:
    assert list_suppliers(tmp_path) == ()


@pytest.mark.parametrize("value", ["feed", "feed-2", "a_b"])
def test_safe_supplier_ids(value: str) -> None:
    assert is_safe_supplier_id(value)
    assert require_supplier_id(value) == value


@pytest.mark.parametrize("value", ["", "Feed", "a/b", "../feed", "feed.", None, 1])
def test_unsafe_supplier_ids(value: object) -> None:
    assert not is_safe_supplier_id(value)
    with pytest.raises(SupplierError):
        require_supplier_id(value)


def test_owner_helpers_round_trip() -> None:
    owner = supplier_owner_id("feed")

    assert owner == "supplier/feed"
    assert supplier_id_from_owner(owner) == "feed"
    assert parse_supplier_owner(owner) == "feed"

    for value in ("feed", "profile/feed", "supplier/", "supplier/a/b", None):
        with pytest.raises(SupplierError):
            supplier_id_from_owner(value)


def test_get_supplier_rejects_a_symlinked_root(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "suppliers").symlink_to(outside, target_is_directory=True)

    with pytest.raises(SupplierError):
        get_supplier(tmp_path, "feed")


def test_list_suppliers_rejects_a_symlinked_or_plain_root(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "suppliers").symlink_to(outside, target_is_directory=True)
    assert list_suppliers(tmp_path) == ()

    (tmp_path / "suppliers").unlink()
    (tmp_path / "suppliers").write_text("not a directory", encoding="utf-8")
    assert list_suppliers(tmp_path) == ()


def test_list_suppliers_skips_symlinked_and_plain_entries(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed", description="Целый")
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "suppliers" / "link").symlink_to(outside, target_is_directory=True)
    (tmp_path / "suppliers" / "plain").write_text("x", encoding="utf-8")

    assert [supplier.id for supplier in list_suppliers(tmp_path)] == ["feed"]


def test_get_supplier_rejects_a_symlinked_yaml(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed")
    outside = tmp_path / "outside.yaml"
    outside.write_text("description: x\n", encoding="utf-8")
    yaml_path = tmp_path / "suppliers" / "feed" / "supplier.yaml"
    yaml_path.unlink()
    yaml_path.symlink_to(outside)

    with pytest.raises(SupplierError):
        get_supplier(tmp_path, "feed")
