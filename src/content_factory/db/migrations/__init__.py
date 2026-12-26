"""Forward-only schema migrations of the operational database."""

from __future__ import annotations

MIGRATION_MODULES = (
    "content_factory.db.migrations.0001_initial",
    "content_factory.db.migrations.0002_sources",
    "content_factory.db.migrations.0003_photo_refill",
    "content_factory.db.migrations.0004_trusted_devices",
    "content_factory.db.migrations.0005_generator_servers",
    "content_factory.db.migrations.0006_generator_runs",
    "content_factory.db.migrations.0007_generator_seed_bigint",
    "content_factory.db.migrations.0008_step_modes",
    "content_factory.db.migrations.0009_title_failures",
    "content_factory.db.migrations.0010_supplier_sessions",
    "content_factory.db.migrations.0011_supplier_queries",
    "content_factory.db.migrations.0012_supplier_runtime",
    "content_factory.db.migrations.0013_supplier_cycle_indexes",
    "content_factory.db.migrations.0014_retention",
    "content_factory.db.migrations.0015_generator_texts",
    "content_factory.db.migrations.0016_not_null_cycle_keys",
    "content_factory.db.migrations.0017_uniq_claims",
    "content_factory.db.migrations.0018_stock_uniqueization",
    "content_factory.db.migrations.0019_generator_run_kind",
    "content_factory.db.migrations.0020_uniq_target",
    "content_factory.db.migrations.0021_uniq_qc",
    "content_factory.db.migrations.0022_seed_uint64",
    "content_factory.db.migrations.0023_content_manifest",
    "content_factory.db.migrations.0024_delivery_manifest",
    "content_factory.db.migrations.0025_asset_id",
    "content_factory.db.migrations.0026_profile_registry",
    "content_factory.db.migrations.0027_profile_identity",
    "content_factory.db.migrations.0028_uniq_content_id",
    "content_factory.db.migrations.0029_uniq_profile_checks",
    "content_factory.db.migrations.0030_profile_text_data",
    "content_factory.db.migrations.0031_profile_check_prompts",
    "content_factory.db.migrations.0032_generator_prompts",
    "content_factory.db.migrations.0033_profile_multi_channel",
    "content_factory.db.migrations.0034_production_items",
    "content_factory.db.migrations.0035_raw_pool",
    "content_factory.db.migrations.0036_profile_text_bank",
)

__all__ = ["MIGRATION_MODULES"]
