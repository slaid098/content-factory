"""Browser-incident capsule door."""

from content_factory.services.incidents.service import (
    MAX_INCIDENTS,
    get_incident,
    list_incidents,
    prune_incidents,
    record_incident,
)

__all__ = [
    "MAX_INCIDENTS",
    "get_incident",
    "list_incidents",
    "prune_incidents",
    "record_incident",
]
