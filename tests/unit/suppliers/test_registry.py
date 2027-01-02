"""Supplier registry: strict supplier.yaml contract and safe directory access."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from tests.unit.common.supplier_helpers import (
    add_supplier,
    supplier_payload,
    write_supplier_yaml,
)

from content_factory.exceptions.errors import SupplierError
from content_factory.services.suppliers.registry import (
    get_supplier,
    list_suppliers,
)


def test_get_supplier_reads_description(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed", description="Тестовый поставщик")

    supplier = get_supplier(tmp_path, "feed")

    assert supplier.id == "feed"
    assert supplier.directory == tmp_path / "suppliers" / "feed"
    assert supplier.description == "Тестовый поставщик"


def test_get_supplier_allows_missing_description(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed")

    assert get_supplier(tmp_path, "feed").description is None


@pytest.mark.parametrize(
    "payload",
    [
        supplier_payload(description=1),
        supplier_payload(extra={"target": 10}),
        supplier_payload(extra={"refill_at": 2}),
        supplier_payload(extra={"recipe": {"variants": {}}}),
    ],
)
def test_get_supplier_rejects_non_contract_yaml(tmp_path: Path, payload: dict) -> None:
    write_supplier_yaml(tmp_path, "feed", payload)

    with pytest.raises(SupplierError):
        get_supplier(tmp_path, "feed")


@pytest.mark.parametrize("supplier_id", ["", "Feed", "../feed", "feed/x", "fe ed"])
def test_get_supplier_rejects_unsafe_ids(tmp_path: Path, supplier_id: str) -> None:
    with pytest.raises(SupplierError):
        get_supplier(tmp_path, supplier_id)


def test_get_supplier_reports_missing_directory_and_yaml(tmp_path: Path) -> None:
    with pytest.raises(SupplierError, match="не найден"):
        get_supplier(tmp_path, "feed")
    (tmp_path / "suppliers" / "feed").mkdir(parents=True)
    with pytest.raises(SupplierError, match="supplier.yaml"):
        get_supplier(tmp_path, "feed")


def test_get_supplier_rejects_symlinked_root_directory_and_yaml(tmp_path: Path) -> None:
    real = tmp_path / "real"
    add_supplier(real, "feed")
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "suppliers").symlink_to(real / "suppliers", target_is_directory=True)
    with pytest.raises(SupplierError, match="symlink"):
        get_supplier(data_dir, "feed")

    (data_dir / "suppliers").unlink()
    add_supplier(data_dir, "feed")
    shutil.rmtree(data_dir / "suppliers" / "feed")
    (data_dir / "suppliers" / "feed").symlink_to(
        real / "suppliers" / "feed", target_is_directory=True
    )
    with pytest.raises(SupplierError, match="symlink"):
        get_supplier(data_dir, "feed")

    (data_dir / "suppliers" / "feed").unlink()
    (data_dir / "suppliers" / "feed").mkdir()
    (data_dir / "suppliers" / "feed" / "supplier.yaml").symlink_to(
        real / "suppliers" / "feed" / "supplier.yaml"
    )
    with pytest.raises(SupplierError, match="supplier.yaml"):
        get_supplier(data_dir, "feed")


def test_get_supplier_rejects_broken_yaml(tmp_path: Path) -> None:
    write_supplier_yaml(tmp_path, "feed", "description: [\n")

    with pytest.raises(SupplierError):
        get_supplier(tmp_path, "feed")


def test_list_suppliers_is_sorted_and_skips_broken_directories(tmp_path: Path) -> None:
    add_supplier(tmp_path, "second", description="второй")
    add_supplier(tmp_path, "first")
    write_supplier_yaml(tmp_path, "broken", "description: [\n")
    (tmp_path / "suppliers" / "plain-file").write_text("x", encoding="utf-8")

    assert [supplier.id for supplier in list_suppliers(tmp_path)] == ["first", "second"]


def test_list_suppliers_without_root_is_empty(tmp_path: Path) -> None:
    assert list_suppliers(tmp_path) == ()


def test_list_suppliers_skips_symlinked_root(tmp_path: Path) -> None:
    real = tmp_path / "real"
    add_supplier(real, "feed")
    (tmp_path / "suppliers").symlink_to(real / "suppliers", target_is_directory=True)

    assert list_suppliers(tmp_path) == ()
