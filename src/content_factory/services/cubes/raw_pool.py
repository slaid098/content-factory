"""Consumer side of the raw pool: the ``claim`` cube.

The consumer claims verified media from the raw pool through
:class:`ClaimCube`.
"""

from __future__ import annotations

from content_factory.services.cubes.claim import ClaimCube

__all__ = ["ClaimCube"]
