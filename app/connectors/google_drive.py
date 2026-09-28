from __future__ import annotations

import io
from datetime import datetime

from app.connectors.base import ConnectorError, ConnectorScope
from app.connectors.http import BearerAPI
from app.connectors.models import SourceItem


GOOGLE_EXPORTS = {
    "application/vnd.google-apps.document": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", ".docx"),
    "application/vnd.google-apps.spreadsheet": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", ".xlsx"),
    "application/vnd.google-apps.presentation": ("application/vnd.openxmlformats-officedocument.presentationml.presentation", ".pptx"),
}


class GoogleDriveConnector:
    connector_type = "google_drive"

    def __init__(self, connector_id: str, token_provider=None, allow_full_drive: bool = False) -> None:
        self.connector_id = connector_id
        self.display_name = "Google Drive"
        self._token_provider = token_provider
        self.allow_full_drive = allow_full_drive
        self.api = BearerAPI(token_provider, "https://www.googleapis.com/drive/v3") if token_provider else None
        self._download_cache: dict[str, bytes] = {}

    def authenticate(self) -> bool:
        return self._token_provider is not None

    def health_check(self) -> dict[str, object]:
        if not self.api:
            return {"ok": False, "reason": "No OAuth token provider configured"}
        about = self.api.request("GET", "/about", {"fields": "user,storageQuota"})
        return {"ok": True, "user": about.get("user", {})}

    def list_items(self, scope: ConnectorScope | None = None, cursor: str | None = None) -> tuple[list[SourceItem], str | None]:
        if not self.api:
            raise ConnectorError("Google Drive requires an OAuth token provider; tokens are not stored in SQLite.")
        scope = scope or ConnectorScope()
        if scope.file_ids:
            return [self.get_item_metadata(file_id) for file_id in scope.file_ids], None
        if not scope.folder_ids and not self.allow_full_drive:
            raise ConnectorError("No folder selected. Full account sync is disabled for safety.")
        query = self._query(scope)
        params = {"q": query, "pageSize": 100, "fields": "nextPageToken, files(id,name,mimeType,size,createdTime,modifiedTime,md5Checksum,version,webViewLink,parents,trashed)"}
        if cursor:
            params["pageToken"] = cursor
        response = self.api.request("GET", "/files", params)
        return [self._item(x) for x in response.get("files", [])], response.get("nextPageToken")

    def get_changes(self, cursor: str | None = None, scope: ConnectorScope | None = None) -> tuple[list[SourceItem], str | None]:
        scope = scope or ConnectorScope()
        if scope.file_ids:
            return self.list_items(scope, None)
        if not cursor:
            token = self.api.request("GET", "/changes/startPageToken").get("startPageToken")
            items, _ = self.list_items(scope, None)
            return items, token
        response = self.api.request("GET", "/changes", {"pageToken": cursor, "pageSize": 100, "fields": "nextPageToken,newStartPageToken,changes(fileId,removed,file(id,name,mimeType,size,createdTime,modifiedTime,md5Checksum,version,webViewLink,parents,trashed))"})
        items = []
        for change in response.get("changes", []):
            file = change.get("file") or {"id": change.get("fileId"), "name": change.get("fileId"), "trashed": True}
            file["trashed"] = bool(change.get("removed")) or bool(file.get("trashed"))
            items.append(self._item(file))
        return items, response.get("newStartPageToken") or response.get("nextPageToken")

    def get_item_metadata(self, external_id: str) -> SourceItem:
        file = self.api.request("GET", f"/files/{external_id}", {"fields": "id,name,mimeType,size,createdTime,modifiedTime,md5Checksum,version,webViewLink,parents,trashed"})
        return self._item(file)

    def open_content(self, item: SourceItem) -> io.BytesIO:
        if item.external_id not in self._download_cache:
            export = item.metadata.get("export_mime_type")
            if export:
                content = self.api.download(f"/files/{item.external_id}/export", {"mimeType": export})
            else:
                content = self.api.download(f"/files/{item.external_id}", {"alt": "media"})
            self._download_cache[item.external_id] = content
        return io.BytesIO(self._download_cache[item.external_id])

    def _query(self, scope: ConnectorScope) -> str:
        parts = ["trashed = false"]
        if scope.folder_ids:
            folders = " or ".join(f"'{folder}' in parents" for folder in scope.folder_ids)
            parts.append(f"({folders})")
        if scope.include_mime_types:
            parts.append("(" + " or ".join(f"mimeType = '{m}'" for m in scope.include_mime_types) + ")")
        if scope.exclude_mime_types:
            for mime in scope.exclude_mime_types:
                parts.append(f"mimeType != '{mime}'")
        return " and ".join(parts)

    def _item(self, file: dict) -> SourceItem:
        mime = file.get("mimeType")
        is_folder = mime == "application/vnd.google-apps.folder"
        export = GOOGLE_EXPORTS.get(mime)
        name = file.get("name") or file.get("id")
        ext = export[1] if export else ("." + name.rsplit(".", 1)[-1].lower() if "." in name else "")
        metadata = {"parents": file.get("parents", []), "drive_version": file.get("version")}
        if export:
            metadata["export_mime_type"] = export[0]
            metadata["original_google_mime_type"] = mime
        return SourceItem(
            source_item_id=f"{self.connector_id}:{file.get('id')}",
            connector_id=self.connector_id,
            connector_type=self.connector_type,
            external_id=file.get("id"),
            parent_external_id=(file.get("parents") or [None])[0],
            display_name=name,
            original_filename=name + ext if export and not name.lower().endswith(ext) else name,
            mime_type=mime,
            extension=ext,
            size_bytes=int(file["size"]) if file.get("size") else None,
            created_at=self._dt(file.get("createdTime")),
            modified_at=self._dt(file.get("modifiedTime")),
            content_hash=file.get("md5Checksum"),
            etag=str(file.get("version")) if file.get("version") else None,
            source_location=f"gdrive://{file.get('id')}",
            relative_path=name,
            web_url=file.get("webViewLink"),
            is_folder=is_folder,
            is_deleted=bool(file.get("trashed")),
            metadata=metadata,
        )

    def _dt(self, value: str | None) -> datetime | None:
        if not value:
            return None
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
