"""Stock endpoint."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter

from content_factory.config.settings import get_settings
from content_factory.schemas.stock.api import (
    GeneralStockResponse,
    LanguageStockResponse,
    StockResponse,
)
from content_factory.services.catalog import general_languages, language_titles
from content_factory.services.stock.service import collect_stock

stock_router = APIRouter()


@stock_router.get("/stock", response_model=StockResponse)
def get_stock() -> StockResponse:
    """Return stock per added language and the production loop state."""
    settings = get_settings()
    languages = general_languages(settings.data_dir)
    titles = language_titles(settings.data_dir)
    snapshot, state = collect_stock(
        settings.data_dir,
        languages,
        now=datetime.now(UTC),
    )
    return StockResponse(
        generated_at=snapshot.generated_at,
        last_production_at=state.last_production_at,
        captcha_blocked_until=state.captcha_blocked_until,
        captcha_streak=state.captcha_streak,
        zero_runs=state.zero_runs,
        languages=tuple(
            LanguageStockResponse(
                language=row.language,
                label=titles.get(row.language, row.language.upper()),
                stock=row.stock,
                target=row.target,
                deficit=row.deficit,
                titled=row.titled,
                untitled=row.untitled,
                video_bytes=row.video_bytes,
            )
            for row in snapshot.languages
        ),
        general=tuple(
            GeneralStockResponse(
                language=row.language,
                label=titles.get(row.language, row.language.upper()),
                stock=row.stock,
                target=row.target,
            )
            for row in snapshot.general
        ),
    )
