from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class SourceItem:
    source_item_id: str
    connector_id: str
    connector_type: str
    external_id: str
    display_name: str
    parent_external_id: str | None = None
    original_filename: str | None = None
    mime_type: str | None = None
    extension: str = ""
    size_bytes: int | None = None
    created_at: datetime | None = None
    modified_at: datetime | None = None
    content_hash: str | None = None
    etag: str | None = None
    source_location: str | None = None
    relative_path: str | None = None
    web_url: str | None = None
    is_folder: bool = False
    is_deleted: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def filename(self) -> str:
        return self.original_filename or self.display_name or self.external_id
