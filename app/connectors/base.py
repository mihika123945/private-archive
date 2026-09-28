from __future__ import annotations

from dataclasses import dataclass, field
from typing import BinaryIO, Protocol

from app.connectors.models import SourceItem


class ConnectorError(RuntimeError):
    pass


@dataclass
class ConnectorScope:
    include_message_bodies: bool = True
    attachments_only: bool = False
    exclude_spam_trash: bool = True
    date_from: str | None = None
    date_to: str | None = None
    folder_ids: list[str] = field(default_factory=list)
    file_ids: list[str] = field(default_factory=list)
    labels: list[str] = field(default_factory=list)
    include_mime_types: list[str] = field(default_factory=list)
    exclude_mime_types: list[str] = field(default_factory=list)
    metadata: dict[str, str] = field(default_factory=dict)


class SourceConnector(Protocol):
    connector_id: str
    connector_type: str
    display_name: str

    def authenticate(self) -> bool: ...
    def list_items(self, scope: ConnectorScope | None = None, cursor: str | None = None) -> tuple[list[SourceItem], str | None]: ...
    def get_item_metadata(self, external_id: str) -> SourceItem: ...
    def open_content(self, item: SourceItem) -> BinaryIO: ...
    def get_changes(self, cursor: str | None = None, scope: ConnectorScope | None = None) -> tuple[list[SourceItem], str | None]: ...
    def health_check(self) -> dict[str, object]: ...
