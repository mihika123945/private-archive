from __future__ import annotations

import io
from dataclasses import dataclass

from app.connectors.base import ConnectorScope
from app.connectors.models import SourceItem


@dataclass
class FakeObject:
    external_id: str
    name: str
    content: bytes = b""
    mime_type: str = "text/plain"
    parent_external_id: str | None = None
    is_deleted: bool = False
    etag: str | None = None


class FakeConnector:
    connector_type = "fake"

    def __init__(self, connector_id: str = "fake:test", objects: list[FakeObject] | None = None) -> None:
        self.connector_id = connector_id
        self.display_name = "Fake Connector"
        self.objects = {x.external_id: x for x in objects or []}
        self.list_calls = 0

    def authenticate(self) -> bool:
        return True

    def list_items(self, scope: ConnectorScope | None = None, cursor: str | None = None) -> tuple[list[SourceItem], str | None]:
        self.list_calls += 1
        return [self._item(x) for x in self.objects.values()], None

    def get_changes(self, cursor: str | None = None, scope: ConnectorScope | None = None) -> tuple[list[SourceItem], str | None]:
        return self.list_items(scope, cursor)

    def get_item_metadata(self, external_id: str) -> SourceItem:
        return self._item(self.objects[external_id])

    def open_content(self, item: SourceItem) -> io.BytesIO:
        return io.BytesIO(self.objects[item.external_id].content)

    def health_check(self) -> dict[str, object]:
        return {"ok": True, "items": len(self.objects)}

    def upsert(self, obj: FakeObject) -> None:
        self.objects[obj.external_id] = obj

    def delete(self, external_id: str) -> None:
        obj = self.objects[external_id]
        self.objects[external_id] = FakeObject(obj.external_id, obj.name, obj.content, obj.mime_type, obj.parent_external_id, True, obj.etag)

    def _item(self, obj: FakeObject) -> SourceItem:
        ext = "." + obj.name.rsplit(".", 1)[-1].lower() if "." in obj.name else ""
        return SourceItem(
            source_item_id=f"{self.connector_id}:{obj.external_id}",
            connector_id=self.connector_id,
            connector_type=self.connector_type,
            external_id=obj.external_id,
            parent_external_id=obj.parent_external_id,
            display_name=obj.name,
            original_filename=obj.name,
            mime_type=obj.mime_type,
            extension=ext,
            size_bytes=len(obj.content),
            etag=obj.etag,
            source_location=f"fake://{obj.external_id}",
            relative_path=obj.name,
            is_deleted=obj.is_deleted,
        )
