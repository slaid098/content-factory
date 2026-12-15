"""Compatibility normalization for profile URLs built by the existing UI.

The current frontend splits profile ids on ``/`` to build detail, prompt and
production URLs. For a canonical flat id such as ``profile_1`` that produces a
trailing slash and repeated slashes (``/profiles/profile_1//prompts``). These
URLs are normalized before routing, so the canonical flat routes resolve
without changing the frontend.
"""

from __future__ import annotations

from urllib.parse import quote

from starlette.types import ASGIApp, Receive, Scope, Send

_PROFILE_PREFIXES = (
    "/api/v1/content/profiles",
    "/api/v1/production/profiles",
)


def normalize_profile_path(path: str) -> str:
    """Collapse repeated slashes and trailing slash under profile prefixes."""
    if not any(path == prefix or path.startswith(f"{prefix}/") for prefix in _PROFILE_PREFIXES):
        return path
    parts = [segment for segment in path.split("/") if segment]
    return "/" + "/".join(parts) if parts else "/"


class ProfilePathCompatMiddleware:
    """Normalize legacy frontend profile URLs before FastAPI route matching."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Rewrite the request path when it carries empty profile segments."""
        if scope["type"] == "http":
            path = str(scope.get("path") or "")
            normalized = normalize_profile_path(path)
            if normalized != path:
                scope = {**scope, "path": normalized}
                scope["raw_path"] = quote(normalized, safe="/").encode("ascii")
        await self.app(scope, receive, send)


__all__ = ["ProfilePathCompatMiddleware", "normalize_profile_path"]
