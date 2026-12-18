from __future__ import annotations

from darkroom.storage.models import Export


def staging_name(export: Export) -> str:
    return f"export-{export.id}"
