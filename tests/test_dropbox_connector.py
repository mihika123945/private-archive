from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import pytest

from app.connectors.dropbox import DropboxConnector
from app.connectors.base import ConnectorScope
from app.connectors.dropbox_oauth import (
    DROPBOX_KEYRING_SERVICE,
    DROPBOX_SCOPES,
    DropboxOAuthClient,
    credential_write_diagnostic,
    dropbox_refresh_username,
    load_dropbox_token,
    store_dropbox_token,
    validate_windows_keyring_roundtrip,
    validate_dropbox_token_response,
)
from app.database import MetadataRepository
from app.ingestion.connectors import ConnectorSyncService
from app.ingestion.policy import IngestionPolicy, ProcessingBudget, ProcessingLevel, PrivacyLevel
from app.ui.processing_queue import processing_queue_rows
from app.ui.dropbox_ui import (
    DROPBOX_SERVICE,
    merge_dropbox_selection,
    mark_dropbox_items_ready_for_processing,
    oauth_state_matches,
    save_dropbox_selection,
    selected_dropbox_folders,
    selected_dropbox_items,
)


class MemoryStore:
    def __init__(self) -> None:
        self.values = {}
        self.secrets = {}
        self.secret_writes = []

    def get(self, service: str, account: str) -> dict | None:
        return self.values.get((service, account))

    def set(self, service: str, account: str, value: dict) -> None:
        self.values[(service, account)] = dict(value)

    def get_secret(self, service: str, account: str) -> str | None:
        return self.secrets.get((service, account))

    def set_secret(self, service: str, account: str, value: str) -> None:
        self.secret_writes.append((service, account, value))
        self.secrets[(service, account)] = value

    def delete(self, service: str, account: str) -> None:
        self.values.pop((service, account), None)
        self.secrets.pop((service, account), None)


class FailingSecretStore(MemoryStore):
    def set_secret(self, service: str, account: str, value: str) -> None:
        raise OSError(1783, "CredWrite", "The stub received bad data.")


class StubDropboxOAuthClient(DropboxOAuthClient):
    def _post(self, payload: dict) -> dict:
        return {"access_token": "access-secret", "refresh_token": "refresh-secret", "expires_in": 14400, "scope": " ".join(DROPBOX_SCOPES)}


class StubDropboxConnector(DropboxConnector):
    def __init__(self):
        super().__init__("dropbox:acct", token_provider=lambda: "token")
        self.calls = []

    def _post(self, path: str, payload: dict) -> dict:
        self.calls.append((path, payload))
        if path == "/users/get_current_account":
            return {"account_id": "dbid:123", "email": "user@example.com", "name": {"display_name": "User Example"}}
        if path == "/files/list_folder" and payload["path"] == "":
            assert payload["recursive"] is False
            return {"entries": [
                {".tag": "folder", "id": "id:docs", "name": "Documents", "path_lower": "/documents"},
                {".tag": "file", "id": "id:file", "name": "readme.txt", "path_lower": "/readme.txt", "size": 42, "server_modified": "2026-08-20T00:00:00Z"},
            ], "has_more": False}
        if path == "/files/list_folder" and payload["path"] == "/documents" and payload["recursive"] is True:
            return {"entries": [
                {".tag": "file", "id": "id:report", "name": "report.xlsx", "path_lower": "/documents/report.xlsx", "path_display": "/Documents/report.xlsx", "size": 84, "server_modified": "2026-08-20T00:00:00Z"},
                {".tag": "file", "id": "id:nested", "name": "nested.pdf", "path_lower": "/documents/tax/nested.pdf", "path_display": "/Documents/Tax/nested.pdf", "size": 128, "server_modified": "2026-08-20T00:00:00Z"},
            ], "has_more": False}
        if path == "/files/list_folder" and payload["path"] == "/documents":
            assert payload["recursive"] is False
            return {"entries": [
                {".tag": "folder", "id": "id:tax", "name": "Tax", "path_lower": "/documents/tax"},
                {".tag": "file", "id": "id:report", "name": "report.xlsx", "path_lower": "/documents/report.xlsx", "size": 84},
            ], "has_more": False}
        if path == "/files/get_metadata":
            assert payload["path"] in {"id:file", "/readme.txt"}
            return {".tag": "file", "id": "id:file", "name": "readme.txt", "path_lower": "/readme.txt", "path_display": "/readme.txt", "size": 42, "server_modified": "2026-08-20T00:00:00Z"}
        raise AssertionError((path, payload))


class PaginatedDropboxConnector(DropboxConnector):
    def __init__(self):
        super().__init__("dropbox:acct", token_provider=lambda: "token")
        self.calls = []

    def _post(self, path: str, payload: dict) -> dict:
        self.calls.append((path, payload))
        if path == "/files/list_folder":
            assert payload["recursive"] is False
            assert payload["limit"] == 25
            return {"entries": [
                {".tag": "file", "id": "id:one", "name": "one.pdf", "path_lower": "/one.pdf", "size": 1},
            ], "cursor": "cursor-2", "has_more": True}
        if path == "/files/list_folder/continue":
            assert payload == {"cursor": "cursor-2"}
            return {"entries": [
                {".tag": "file", "id": "id:two", "name": "two.pdf", "path_lower": "/two.pdf", "size": 2},
            ], "cursor": "cursor-3", "has_more": False}
        raise AssertionError((path, payload))


def repo(tmp_path):
    r = MetadataRepository(tmp_path / "state.db")
    r.initialize()
    return r


def test_dropbox_oauth_url_uses_offline_and_read_only_scopes():
    client = DropboxOAuthClient("app-key", "app-secret", "http://localhost:8501", MemoryStore(), DROPBOX_SERVICE, "pending")

    session = client.begin()
    params = parse_qs(urlparse(session.authorization_url).query)

    assert params["client_id"] == ["app-key"]
    assert params["redirect_uri"] == ["http://localhost:8501"]
    assert params["response_type"] == ["code"]
    assert params["token_access_type"] == ["offline"]
    assert set(params["scope"][0].split()) == set(DROPBOX_SCOPES)
    assert not any(scope for scope in params["scope"][0].split() if "write" in scope or "sharing" in scope)


def test_dropbox_oauth_state_validation():
    assert oauth_state_matches({"state": "abc"}, "abc")
    assert not oauth_state_matches({"state": "abc"}, "wrong")
    assert not oauth_state_matches(None, "abc")


def test_dropbox_token_exchange_uses_secure_store_reference_only():
    store = MemoryStore()
    client = StubDropboxOAuthClient("app-key", "app-secret", "http://localhost:8501", store, DROPBOX_SERVICE, "dropbox:dbid:123")

    token = client.exchange_code("code")
    store_dropbox_token(store, "dropbox:dbid:123", token)

    assert token["refresh_token"] == "refresh-secret"
    assert store.get(DROPBOX_SERVICE, "dropbox:dbid:123") is None
    assert load_dropbox_token(store, "dropbox:dbid:123")["refresh_token"] == "refresh-secret"
    assert len(store.secret_writes) == 1
    assert store.secret_writes[0] == (DROPBOX_KEYRING_SERVICE, dropbox_refresh_username("dropbox:dbid:123"), "refresh-secret")
    assert all(isinstance(value, str) for _, _, value in store.secret_writes)
    assert not any("access" in account for _, account, _ in store.secret_writes)


def test_dropbox_token_storage_rejects_missing_or_structured_secret_values():
    store = MemoryStore()

    with pytest.raises(RuntimeError):
        store_dropbox_token(store, "dropbox:dbid:123", {"access_token": "access-secret", "refresh_token": None})

    with pytest.raises(RuntimeError):
        store_dropbox_token(store, "dropbox:dbid:123", {"access_token": {"value": "secret"}, "refresh_token": "refresh-secret"})

    assert store.secret_writes == []


def test_dropbox_keyring_failure_is_credential_storage_failure_not_exchange_failure():
    store = FailingSecretStore()
    client = StubDropboxOAuthClient("app-key", "app-secret", "http://localhost:8501", store, DROPBOX_SERVICE, "dropbox:dbid:123")

    token = client.exchange_code("code")
    normalized = validate_dropbox_token_response(token)
    with pytest.raises(OSError) as error:
        store_dropbox_token(store, "dropbox:dbid:123", normalized)

    assert error.value.args[:2] == (1783, "CredWrite")
    assert token["access_token"] == "access-secret"


def test_dropbox_credential_diagnostics_do_not_expose_secret_values():
    diagnostic = credential_write_diagnostic("Dropbox refresh token", "secret-value")

    assert diagnostic == {"logical_name": "Dropbox refresh token", "type": "str", "length": 12}
    assert "secret-value" not in str(diagnostic)


def test_dropbox_windows_keyring_synthetic_roundtrip_uses_project_abstraction():
    store = MemoryStore()

    result = validate_windows_keyring_roundtrip(store, 64)

    assert result == {"write": True, "read": True, "delete": True}
    assert store.get_secret(DROPBOX_KEYRING_SERVICE, "dropbox-test") is None


def test_dropbox_account_identity_retrieval():
    connector = StubDropboxConnector()
    profile = connector.current_account()
    assert profile["account_id"] == "dbid:123"
    assert profile["email"] == "user@example.com"
    assert profile["display_name"] == "User Example"


def test_dropbox_root_and_nested_metadata_listing_downloads_zero_bytes():
    connector = StubDropboxConnector()
    root = connector.list_folder("")
    nested = connector.list_folder("/documents")

    assert [entry.name for entry in root] == ["Documents", "readme.txt"]
    assert root[0].kind == "folder"
    assert root[1].size == 42
    assert nested[0].path_lower == "/documents/tax"
    assert connector.content_downloads == 0


def test_dropbox_root_loads_only_direct_children_and_nested_navigation_is_lazy():
    connector = StubDropboxConnector()

    root = connector.list_folder_page("", limit=50)
    nested = connector.list_folder_page("/documents", limit=50)

    assert [entry.name for entry in root.entries] == ["Documents", "readme.txt"]
    assert [entry.name for entry in nested.entries] == ["Tax", "report.xlsx"]
    assert connector.calls[0] == ("/files/list_folder", {"path": "", "recursive": False, "include_deleted": False, "limit": 50})
    assert connector.calls[1] == ("/files/list_folder", {"path": "/documents", "recursive": False, "include_deleted": False, "limit": 50})
    assert not any(call[0] == "/files/list_folder/continue" for call in connector.calls)
    assert connector.content_downloads == 0


def test_dropbox_current_folder_pagination_does_not_recursive_list():
    connector = PaginatedDropboxConnector()

    page1 = connector.list_folder_page("", limit=25)
    page2 = connector.list_folder_page("", cursor=page1.cursor, limit=25)

    assert [entry.name for entry in page1.entries] == ["one.pdf"]
    assert page1.has_more is True
    assert [entry.name for entry in page2.entries] == ["two.pdf"]
    assert page2.has_more is False
    assert connector.content_downloads == 0


def test_dropbox_open_content_is_disabled_for_metadata_only_step():
    connector = StubDropboxConnector()
    with pytest.raises(Exception):
        connector.open_content(object())
    assert connector.content_downloads == 1


def test_dropbox_selected_folder_persistence_is_per_account(tmp_path):
    r = repo(tmp_path)
    for account_id in ("dropbox:dbid:1", "dropbox:dbid:2"):
        r.ensure_connector(account_id, "dropbox", account_id, "CONNECTED")
        r.ensure_connector_account(account_id, account_id, account_id, "CONNECTED", f"keyring:{DROPBOX_SERVICE}:{account_id}", {"scopes": DROPBOX_SCOPES, "selected_folders": []})
    account = {"account_id": "dropbox:dbid:1", "connector_id": "dropbox:dbid:1"}

    save_dropbox_selection(r, account, [{"id": "id:docs", "path_lower": "/documents", "path_display": "/Documents", "name": "Documents", "type": "FOLDER"}])

    assert selected_dropbox_folders(r, "dropbox:dbid:1") == [{"id": "id:docs", "path_lower": "/documents", "path_display": "/Documents", "name": "Documents", "type": "FOLDER"}]
    assert selected_dropbox_folders(r, "dropbox:dbid:2") == []


def test_dropbox_selection_supports_files_folders_and_add_more_later(tmp_path):
    r = repo(tmp_path)
    r.ensure_connector("dropbox:dbid:1", "dropbox", "dropbox", "CONNECTED")
    r.ensure_connector_account("dropbox:dbid:1", "dropbox:dbid:1", "dbid:1", "CONNECTED", f"keyring:{DROPBOX_SERVICE}:dropbox:dbid:1", {"scopes": DROPBOX_SCOPES, "selected_items": []})
    account = {"account_id": "dropbox:dbid:1", "connector_id": "dropbox:dbid:1"}

    save_dropbox_selection(r, account, [
        {"id": "id:file1", "path_lower": "/work/report.xlsx", "path_display": "/Work/report.xlsx", "name": "report.xlsx", "type": "FILE"},
    ])
    save_dropbox_selection(r, account, selected_dropbox_items(r, "dropbox:dbid:1") + [
        {"id": "id:folder1", "path_lower": "/finance", "path_display": "/Finance", "name": "Finance", "type": "FOLDER"},
    ])

    items = selected_dropbox_items(r, "dropbox:dbid:1")
    assert [item["type"] for item in items] == ["FILE", "FOLDER"]
    assert {item["path_lower"] for item in items} == {"/work/report.xlsx", "/finance"}


def test_dropbox_parent_folder_redundancy_removes_child_files():
    existing = [
        {"id": "id:statement", "path_lower": "/finance/2026/statement.pdf", "path_display": "/Finance/2026/statement.pdf", "name": "statement.pdf", "type": "FILE"},
        {"id": "id:notes", "path_lower": "/notes.docx", "path_display": "/notes.docx", "name": "notes.docx", "type": "FILE"},
    ]

    merged = merge_dropbox_selection(existing, [
        {"id": "id:finance", "path_lower": "/finance", "path_display": "/Finance", "name": "Finance", "type": "FOLDER"},
        {"id": "id:statement", "path_lower": "/finance/2026/statement.pdf", "path_display": "/Finance/2026/statement.pdf", "name": "statement.pdf", "type": "FILE"},
    ])

    assert {item["path_lower"] for item in merged} == {"/notes.docx", "/finance"}


def test_dropbox_child_file_not_added_when_parent_folder_already_selected():
    merged = merge_dropbox_selection([
        {"id": "id:finance", "path_lower": "/finance", "path_display": "/Finance", "name": "Finance", "type": "FOLDER"},
    ], [
        {"id": "id:statement", "path_lower": "/finance/2026/statement.pdf", "path_display": "/Finance/2026/statement.pdf", "name": "statement.pdf", "type": "FILE"},
    ])

    assert len(merged) == 1
    assert merged[0]["path_lower"] == "/finance"


def test_dropbox_clear_selection_persists_empty_scope(tmp_path):
    r = repo(tmp_path)
    r.ensure_connector("dropbox:dbid:1", "dropbox", "dropbox", "CONNECTED")
    r.ensure_connector_account("dropbox:dbid:1", "dropbox:dbid:1", "dbid:1", "CONNECTED", f"keyring:{DROPBOX_SERVICE}:dropbox:dbid:1", {"scopes": DROPBOX_SCOPES, "selected_items": []})
    account = {"account_id": "dropbox:dbid:1", "connector_id": "dropbox:dbid:1"}

    save_dropbox_selection(r, account, [{"id": "id:docs", "path_lower": "/documents", "type": "FOLDER"}])
    save_dropbox_selection(r, account, [])

    assert selected_dropbox_items(r, "dropbox:dbid:1") == []


def test_dropbox_metadata_only_does_not_create_processing_artifacts(tmp_path):
    r = repo(tmp_path)
    connector = StubDropboxConnector()
    connector.current_account()
    connector.list_folder("")
    with r.connect() as db:
        chunks = db.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='chunks'").fetchone()[0]
        embeddings = db.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='embeddings'").fetchone()[0]
        dropbox_items = db.execute("SELECT COUNT(*) FROM source_items WHERE connector_type='dropbox'").fetchone()[0]
    assert chunks == 0
    assert embeddings == 0
    assert dropbox_items == 0


def test_dropbox_list_items_syncs_selected_file_and_selected_folder_recursively():
    connector = StubDropboxConnector()
    scope = ConnectorScope(metadata={"selected_items": """[
        {"id":"id:file","path_lower":"id:file","type":"FILE"},
        {"id":"id:docs","path_lower":"/documents","type":"FOLDER"}
    ]"""})

    items, cursor = connector.list_items(scope)

    assert cursor is None
    assert [item.display_name for item in items] == ["readme.txt", "report.xlsx", "nested.pdf"]
    recursive_calls = [payload for path, payload in connector.calls if path == "/files/list_folder" and payload.get("recursive") is True]
    assert recursive_calls == [{"path": "/documents", "recursive": True, "include_deleted": False, "limit": 100}]
    assert connector.content_downloads == 0


def test_dropbox_metadata_sync_creates_inventory_without_content_downloads(tmp_path):
    r = repo(tmp_path)
    connector = StubDropboxConnector()
    r.ensure_connector("dropbox:acct", "dropbox", "Dropbox", "CONNECTED")
    r.ensure_connector_account("dropbox:acct", "dropbox:acct", "dbid:1", "CONNECTED", f"keyring:{DROPBOX_SERVICE}:dropbox:acct", {"scopes": DROPBOX_SCOPES, "selected_items": [
        {"id": "id:docs", "path_lower": "/documents", "path_display": "/Documents", "name": "Documents", "type": "FOLDER"}
    ]})
    scope = ConnectorScope(metadata={"selected_items": """[
        {"id":"id:docs","path_lower":"/documents","path_display":"/Documents","name":"Documents","type":"FOLDER"}
    ]"""})
    policy = IngestionPolicy(processing_level=ProcessingLevel.METADATA_ONLY, privacy_level=PrivacyLevel.LOCAL_ONLY)

    metrics = ConnectorSyncService(r, policy=policy, budget=ProcessingBudget(max_files_per_sync=10)).sync(connector, scope, "dropbox:acct")
    mark_dropbox_items_ready_for_processing(r, "dropbox:acct")

    assert metrics.status == "COMPLETE"
    assert metrics.items_listed == 2
    assert metrics.bytes_downloaded == 0
    assert connector.content_downloads == 0
    with r.connect() as db:
        rows = db.execute("SELECT display_name,connector_type,progressive_state,scope_status FROM source_items WHERE connector_type='dropbox' ORDER BY display_name").fetchall()
    assert [(row["display_name"], row["connector_type"], row["progressive_state"], row["scope_status"]) for row in rows] == [
        ("nested.pdf", "dropbox", "DISCOVERED", "ACTIVE_SCOPE"),
        ("report.xlsx", "dropbox", "DISCOVERED", "ACTIVE_SCOPE"),
    ]


def test_dropbox_files_appear_in_shared_processing_queue(tmp_path):
    r = repo(tmp_path)
    connector = StubDropboxConnector()
    r.ensure_connector("dropbox:acct", "dropbox", "Dropbox", "CONNECTED")
    r.ensure_connector_account("dropbox:acct", "dropbox:acct", "dbid:1", "CONNECTED", f"keyring:{DROPBOX_SERVICE}:dropbox:acct", {"scopes": DROPBOX_SCOPES, "selected_items": [
        {"id": "id:docs", "path_lower": "/documents", "path_display": "/Documents", "name": "Documents", "type": "FOLDER"}
    ]})
    scope = ConnectorScope(metadata={"selected_items": """[
        {"id":"id:docs","path_lower":"/documents","path_display":"/Documents","name":"Documents","type":"FOLDER"}
    ]"""})
    ConnectorSyncService(r, policy=IngestionPolicy(processing_level=ProcessingLevel.METADATA_ONLY, privacy_level=PrivacyLevel.LOCAL_ONLY)).sync(connector, scope, "dropbox:acct")
    mark_dropbox_items_ready_for_processing(r, "dropbox:acct")

    rows = processing_queue_rows(r, "Dropbox")

    assert {row["filename"] for row in rows} == {"nested.pdf", "report.xlsx"}
    assert all(row["source"] == "Dropbox" for row in rows)
    assert all(row["status"] == "Ready" for row in rows)
