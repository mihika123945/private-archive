from __future__ import annotations

import json
import io
import mimetypes
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import PurePosixPath

from app.connectors.base import ConnectorError, ConnectorScope
from app.connectors.models import SourceItem


DROPBOX_API = "https://api.dropboxapi.com/2"
DROPBOX_CONTENT = "https://content.dropboxapi.com/2"


@dataclass(frozen=True)
class DropboxEntry:
    entry_id: str
    path_lower: str
    name: str
    kind: str
    size: int | None = None
    client_modified: str | None = None
    server_modified: str | None = None


@dataclass(frozen=True)
class DropboxPage:
    entries: list[DropboxEntry]
    cursor: str | None
    has_more: bool


class DropboxConnector:
    connector_type = "dropbox"

    def __init__(self, connector_id: str, token_provider=None, account_email: str | None = None) -> None:
        self.connector_id = connector_id
        self.display_name = "Dropbox"
        self.account_email = account_email or connector_id
        self._token_provider = token_provider
        self.content_downloads = 0

    def authenticate(self) -> bool:
        return self._token_provider is not None

    def health_check(self) -> dict[str, object]:
        profile = self.current_account()
        return {"ok": True, "email": profile.get("email"), "account_id": profile.get("account_id")}

    def current_account(self) -> dict[str, object]:
        data = self._post("/users/get_current_account", {})
        name = data.get("name") or {}
        return {
            "account_id": data.get("account_id"),
            "email": data.get("email"),
            "display_name": name.get("display_name") or name.get("familiar_name") or data.get("email"),
        }

    def list_folder_page(self, path: str = "", cursor: str | None = None, limit: int = 50) -> DropboxPage:
        if cursor:
            response = self._post("/files/list_folder/continue", {"cursor": cursor})
        else:
            payload = {"path": path if path != "/" else "", "recursive": False, "include_deleted": False, "limit": int(limit)}
            response = self._post("/files/list_folder", payload)
        return DropboxPage(
            entries=[self._entry(row) for row in response.get("entries", [])],
            cursor=response.get("cursor"),
            has_more=bool(response.get("has_more")),
        )

    def list_folder(self, path: str = "") -> list[DropboxEntry]:
        payload = {"path": path if path != "/" else "", "recursive": False, "include_deleted": False, "limit": 100}
        response = self._post("/files/list_folder", payload)
        entries = list(response.get("entries", []))
        while response.get("has_more"):
            response = self._post("/files/list_folder/continue", {"cursor": response["cursor"]})
            entries.extend(response.get("entries", []))
        return [self._entry(row) for row in entries]

    def list_items(self, scope: ConnectorScope | None = None, cursor: str | None = None):
        scope = scope or ConnectorScope()
        selected = _selected_scope_items(scope)
        if not selected:
            raise ConnectorError("No Dropbox files or folders selected. Full account sync is disabled for safety.")
        if cursor:
            response = self._post("/files/list_folder/continue", {"cursor": cursor})
            return [self._item(row) for row in response.get("entries", [])], response.get("cursor") if response.get("has_more") else None
        items: list[SourceItem] = []
        next_cursor = None
        for selected_item in selected:
            item_type = str(selected_item.get("type") or "").upper()
            path = selected_item.get("path_lower") or selected_item.get("id")
            if not path:
                continue
            if item_type == "FILE":
                items.append(self.get_item_metadata(str(path)))
            elif item_type == "FOLDER":
                page = self._post("/files/list_folder", {"path": str(path), "recursive": True, "include_deleted": False, "limit": 100})
                items.extend(self._item(row) for row in page.get("entries", []))
                next_cursor = page.get("cursor") if page.get("has_more") else next_cursor
        return items, next_cursor

    def get_changes(self, cursor: str | None = None, scope: ConnectorScope | None = None):
        return self.list_items(scope, cursor)

    def get_item_metadata(self, external_id: str) -> SourceItem:
        row = self._post("/files/get_metadata", {"path": external_id, "include_deleted": False})
        return self._item(row)

    def open_content(self, item: SourceItem):
        self.content_downloads += 1
        request = urllib.request.Request(
            DROPBOX_CONTENT + "/files/download",
            data=b"",
            headers={
                "Authorization": f"Bearer {self._token_provider()}",
                "Dropbox-API-Arg": json.dumps({"path": item.external_id}),
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return io.BytesIO(response.read())
        except urllib.error.HTTPError as error:
            if error.code == 401:
                raise ConnectorError("Dropbox access token expired or was revoked; reconnect the account.") from error
            raise ConnectorError(f"Dropbox content download failed: HTTP {error.code}") from error

    def _post(self, path: str, payload: dict) -> dict:
        if not self._token_provider:
            raise ConnectorError("Dropbox requires an OAuth token provider.")
        request = urllib.request.Request(
            DROPBOX_API + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Authorization": f"Bearer {self._token_provider()}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            if error.code == 401:
                raise ConnectorError("Dropbox access token expired or was revoked; reconnect the account.") from error
            if error.code == 429:
                raise ConnectorError("Dropbox rate limit reached; please retry later.") from error
            raise ConnectorError(f"Dropbox API request failed: HTTP {error.code}") from error

    @staticmethod
    def _entry(row: dict) -> DropboxEntry:
        kind = str(row.get(".tag") or "unknown")
        return DropboxEntry(
            entry_id=str(row.get("id") or row.get("path_lower") or row.get("name") or ""),
            path_lower=str(row.get("path_lower") or ""),
            name=str(row.get("name") or ""),
            kind=kind,
            size=row.get("size") if kind == "file" else None,
            client_modified=row.get("client_modified"),
            server_modified=row.get("server_modified"),
        )

    def _item(self, row: dict) -> SourceItem:
        entry = self._entry(row)
        ext = PurePosixPath(entry.name).suffix.lower()
        mime = mimetypes.guess_type(entry.name)[0]
        modified = _dt(entry.server_modified or entry.client_modified)
        return SourceItem(
            source_item_id=f"{self.connector_id}:{entry.entry_id}",
            connector_id=self.connector_id,
            connector_type=self.connector_type,
            external_id=entry.entry_id if entry.entry_id.startswith("id:") else entry.path_lower,
            parent_external_id=_parent_path(entry.path_lower),
            display_name=entry.name,
            original_filename=entry.name,
            mime_type=mime,
            extension=ext,
            size_bytes=entry.size,
            modified_at=modified,
            etag=str(row.get("rev") or row.get("content_hash") or ""),
            source_location=f"dropbox://{entry.path_lower or entry.entry_id}",
            relative_path=entry.path_lower.lstrip("/"),
            web_url=row.get("preview_url"),
            is_folder=entry.kind == "folder",
            is_deleted=entry.kind == "deleted",
            metadata={
                "dropbox_id": entry.entry_id,
                "path_lower": entry.path_lower,
                "path_display": row.get("path_display") or entry.path_lower,
                "rev": row.get("rev"),
                "content_hash": row.get("content_hash"),
                "kind": entry.kind,
            },
        )


def _selected_scope_items(scope: ConnectorScope) -> list[dict]:
    raw = scope.metadata.get("selected_items") if scope and scope.metadata else None
    if isinstance(raw, str) and raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [row for row in parsed if isinstance(row, dict)]
        except json.JSONDecodeError:
            return []
    items = []
    items.extend({"id": fid, "path_lower": fid, "type": "FILE"} for fid in scope.file_ids)
    items.extend({"id": fid, "path_lower": fid, "type": "FOLDER"} for fid in scope.folder_ids)
    return items


def _dt(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _parent_path(path: str) -> str | None:
    if not path or "/" not in path.strip("/"):
        return None
    return "/" + "/".join(path.strip("/").split("/")[:-1])
