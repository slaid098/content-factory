"""Run the overlay batch CLI: ``python -m content_factory.cli.overlay``."""

from __future__ import annotations

from content_factory.services.generator import overlay_main

if __name__ == "__main__":
    raise SystemExit(overlay_main())
