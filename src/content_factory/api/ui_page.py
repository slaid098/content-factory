"""Partner delivery page served by the API."""

from __future__ import annotations

import re
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse
from starlette.responses import Response
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

UI_DIR = Path(__file__).with_name("ui")

# Vite puts an eight-character content hash before the extension.
_HASHED_NAME = re.compile(r"-[A-Za-z0-9_-]{8,}\.[A-Za-z0-9]+$")
_IMMUTABLE = "public, max-age=31536000, immutable"
_REVALIDATE = "no-cache"

ui_router = APIRouter()


def _cache_control_for_asset(path: str) -> str:
    """Return the cache policy for one ``/ui`` asset path.

    A content-hashed file never changes its content, so it may be cached
    forever. Any other file must be revalidated before the browser reuses it.
    """
    return _IMMUTABLE if _HASHED_NAME.search(path) else _REVALIDATE


class UIStaticFiles(StaticFiles):
    """Serve ``/ui`` assets with a cache policy matched to their names."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        """Return the static response with its ``Cache-Control`` header set."""
        response = await super().get_response(path, scope)
        if response.status_code == 200:
            response.headers["Cache-Control"] = _cache_control_for_asset(path)
        return response


@ui_router.get("/", response_class=FileResponse, include_in_schema=False)
def get_ui_page() -> FileResponse:
    """Return the partner delivery page.

    ``DeviceGateMiddleware`` closes the page: a browser without an active
    ``device_token`` cookie gets the 403 page instead. The reverse proxy only
    injects the delivery token for ``/api/v1/content/`` requests.
    """
    return FileResponse(
        UI_DIR / "index.html",
        media_type="text/html",
        headers={"Cache-Control": "no-cache"},
    )
