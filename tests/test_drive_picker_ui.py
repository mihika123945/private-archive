from pathlib import Path

from app.database import MetadataRepository
from app.ui.google_drive_ui import (
    MAX_DRIVE_SELECTION_ITEMS,
    DRIVE_ACCOUNT,
    DRIVE_CONNECTOR_ID,
    DRIVE_SERVICE,
    drive_account_summary,
    migrate_legacy_drive_account,
    _merge_picker_selection,
    _remove_selected_item,
    _save_drive_selection,
    _selection_rows,
    _would_exceed_selection_limit,
)
from app.ui.processing_queue import processing_account_filters, processing_queue_rows


class MemoryStore:
    def __init__(self) -> None:
        self.values = {}

    def get(self, service: str, account: str):
        return self.values.get((service, account))

    def set(self, service: str, account: str, value) -> None:
        self.values[(service, account)] = value

    def delete(self, service: str, account: str) -> None:
        self.values.pop((service, account), None)


def test_multiple_file_ids_returned_and_persisted(tmp_path):
    repo = MetadataRepository(tmp_path / "state.db")
    repo.initialize()
    repo.ensure_connector("google_drive:default", "google_drive", "Google Drive", "CONNECTED")
    repo.ensure_connector_account("google_drive:default", "google_drive:default", "default", "CONNECTED", "keyring:test", {})
    picked = [
        {"id": "file-1", "name": "A.pdf", "mimeType": "application/pdf", "type": "document", "isFolder": False},
        {"id": "file-2", "name": "B.docx", "mimeType": "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "type": "document", "isFolder": False},
    ]
    items, files, folders = _merge_picker_selection([], [], [], picked)
    _save_drive_selection(repo, items, files, folders)
    row = repo.connector_account("google_drive:default")
    assert "file-1" in row["scope_json"] and "file-2" in row["scope_json"]
    assert "folder_ids\": []" in row["scope_json"]


def test_existing_selection_rows_and_folder_merge():
    items, files, folders = _merge_picker_selection(
        [{"id": "old", "name": "Old.pdf", "mimeType": "application/pdf", "isFolder": False}],
        ["old"],
        [],
        [{"id": "folder-1", "name": "Test Folder", "mimeType": "application/vnd.google-apps.folder", "type": "folder", "isFolder": True}],
    )
    rows = _selection_rows(items, files, folders)
    assert files == ["old"]
    assert folders == ["folder-1"]
    assert {"Name": "Test Folder", "Type": "folder", "Drive ID": "folder-1"} in rows


def test_files_from_different_picker_sessions_are_deduped():
    items, files, folders = _merge_picker_selection(
        [],
        [],
        [],
        [{"id": "file-1", "name": "A.pdf", "mimeType": "application/pdf", "isFolder": False}],
    )
    items, files, folders = _merge_picker_selection(
        items,
        files,
        folders,
        [
            {"id": "file-1", "name": "A.pdf", "mimeType": "application/pdf", "isFolder": False},
            {"id": "file-2", "name": "Nested/B.pdf", "mimeType": "application/pdf", "isFolder": False},
        ],
    )
    assert files == ["file-1", "file-2"]
    assert folders == []
    assert len(items) == 2


def test_remove_individual_selected_item():
    items, files, folders = _merge_picker_selection(
        [],
        [],
        [],
        [
            {"id": "file-1", "name": "A.pdf", "mimeType": "application/pdf", "isFolder": False},
            {"id": "folder-1", "name": "Folder", "mimeType": "application/vnd.google-apps.folder", "type": "folder", "isFolder": True},
        ],
    )
    items, files, folders = _remove_selected_item(items, files, folders, "file-1")
    assert files == []
    assert folders == ["folder-1"]
    assert [item["id"] for item in items] == ["folder-1"]


def test_selection_limit_blocks_new_unique_items():
    selected = [{"id": f"file-{index}"} for index in range(MAX_DRIVE_SELECTION_ITEMS)]
    assert not _would_exceed_selection_limit(selected, [{"id": "file-1"}])
    assert _would_exceed_selection_limit(selected, [{"id": "file-new"}])


def test_clear_selection_persists_empty_scope(tmp_path):
    repo = MetadataRepository(tmp_path / "state.db")
    repo.initialize()
    repo.ensure_connector("google_drive:default", "google_drive", "Google Drive", "CONNECTED")
    repo.ensure_connector_account("google_drive:default", "google_drive:default", "default", "CONNECTED", "keyring:test", {})
    _save_drive_selection(repo, [], [], [])
    row = repo.connector_account("google_drive:default")
    assert '"selection_type": "none"' in row["scope_json"]
    assert '"file_ids": []' in row["scope_json"]
    assert '"folder_ids": []' in row["scope_json"]


def test_drive_selection_is_isolated_per_account(tmp_path):
    repo = MetadataRepository(tmp_path / "state.db")
    repo.initialize()
    for account_id in ("google_drive:a@example.com", "google_drive:b@example.com"):
        repo.ensure_connector(account_id, "google_drive", account_id, "CONNECTED")
        repo.ensure_connector_account(account_id, account_id, account_id.removeprefix("google_drive:"), "CONNECTED", f"keyring:test:{account_id}", {})

    _save_drive_selection(repo, "google_drive:a@example.com", [{"id": "a-file", "name": "A.pdf"}], ["a-file"], [])
    _save_drive_selection(repo, "google_drive:b@example.com", [{"id": "b-folder", "name": "B"}], [], ["b-folder"])

    assert "a-file" in repo.connector_account("google_drive:a@example.com")["scope_json"]
    assert "b-folder" not in repo.connector_account("google_drive:a@example.com")["scope_json"]
    assert "b-folder" in repo.connector_account("google_drive:b@example.com")["scope_json"]


def test_drive_account_summary_counts_each_account_scope(tmp_path):
    repo = MetadataRepository(tmp_path / "state.db")
    repo.initialize()
    account = {"account_id": "google_drive:a@example.com", "connector_id": "google_drive:a@example.com", "scope_json": ""}
    repo.ensure_connector(account["connector_id"], "google_drive", "Drive A", "CONNECTED")
    repo.ensure_connector_account(account["account_id"], account["connector_id"], "a@example.com", "CONNECTED", "keyring:test", {})
    _save_drive_selection(repo, account["account_id"], [{"id": "file"}, {"id": "folder"}], ["file"], ["folder"])
    account = dict(repo.connector_account(account["account_id"]))

    assert drive_account_summary(repo, account)["selected"] == 2


def test_processing_queue_shows_multiple_drive_accounts(tmp_path):
    from app.connectors.fake import FakeConnector, FakeObject
    from app.ingestion.connectors import ConnectorSyncService
    from app.ingestion.policy import IngestionPolicy, ProcessingLevel

    repo = MetadataRepository(tmp_path / "state.db")
    repo.initialize()
    class FakeDrive(FakeConnector):
        connector_type = "google_drive"
    for suffix in ("a", "b"):
        connector_id = f"google_drive:{suffix}@example.com"
        repo.ensure_connector(connector_id, "google_drive", connector_id, "CONNECTED")
        repo.ensure_connector_account(connector_id, connector_id, f"{suffix}@example.com", "CONNECTED", "keyring:test", {"file_ids": [suffix], "folder_ids": []})
        ConnectorSyncService(repo, tmp_path / f"cache-{suffix}", IngestionPolicy(processing_level=ProcessingLevel.FULL_INDEX)).sync(
            FakeDrive(connector_id=connector_id, objects=[FakeObject(suffix, f"{suffix}.txt", f"{suffix} text".encode())]),
            account_id=connector_id,
        )

    rows = processing_queue_rows(repo, "Google Drive")

    assert {row["filename"] for row in rows} == {"a.txt", "b.txt"}
    assert all(row["source"] == "Google Drive" for row in rows)
    assert {row["account_label"] for row in rows} == {"a@example.com", "b@example.com"}


def test_drive_account_filter_lists_each_drive_account(tmp_path):
    from app.connectors.fake import FakeConnector, FakeObject
    from app.ingestion.connectors import ConnectorSyncService
    from app.ingestion.policy import IngestionPolicy, ProcessingLevel

    repo = MetadataRepository(tmp_path / "state.db")
    repo.initialize()

    class FakeDrive(FakeConnector):
        connector_type = "google_drive"

    for suffix in ("a", "b"):
        connector_id = f"google_drive:{suffix}@example.com"
        repo.ensure_connector(connector_id, "google_drive", connector_id, "CONNECTED")
        repo.ensure_connector_account(connector_id, connector_id, f"{suffix}@example.com", "CONNECTED", "keyring:test", {"file_ids": [suffix], "folder_ids": []})
        with repo.connect() as db:
            db.execute("UPDATE connector_accounts SET email_address=? WHERE account_id=?", (f"{suffix}@example.com", connector_id))
        ConnectorSyncService(repo, tmp_path / f"cache-{suffix}", IngestionPolicy(processing_level=ProcessingLevel.FULL_INDEX)).sync(
            FakeDrive(connector_id=connector_id, objects=[FakeObject(suffix, f"{suffix}.txt", f"{suffix} text".encode())]),
            account_id=connector_id,
        )

    assert processing_account_filters(repo, "Google Drive") == ["All accounts", "a@example.com", "b@example.com"]


def test_legacy_drive_default_rows_migrate_to_account_identity(tmp_path, monkeypatch):
    import app.ui.google_drive_ui as gdu
    from app.connectors.fake import FakeConnector, FakeObject
    from app.ingestion.connectors import ConnectorSyncService
    from app.ingestion.policy import IngestionPolicy, ProcessingLevel
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "test-google-client-id")
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "test-google-client-secret")

    repo = MetadataRepository(tmp_path / "state.db")
    repo.initialize()
    repo.ensure_connector(DRIVE_CONNECTOR_ID, "google_drive", "Google Drive", "CONNECTED")
    repo.ensure_connector_account(DRIVE_CONNECTOR_ID, DRIVE_CONNECTOR_ID, DRIVE_ACCOUNT, "CONNECTED", "keyring:test", {"file_ids": ["legacy-file"], "folder_ids": [], "selected_items": [{"id": "legacy-file"}]})

    class FakeDrive(FakeConnector):
        connector_type = "google_drive"

    ConnectorSyncService(repo, tmp_path / "cache", IngestionPolicy(processing_level=ProcessingLevel.FULL_INDEX)).sync(
        FakeDrive(connector_id=DRIVE_CONNECTOR_ID, objects=[FakeObject("legacy-file", "legacy.txt", b"legacy text")]),
        account_id=DRIVE_ACCOUNT,
    )
    store = MemoryStore()
    store.set(DRIVE_SERVICE, DRIVE_ACCOUNT, {"access_token": "token", "expires_at": 9999999999, "refresh_token": "refresh"})

    class ProfileDrive:
        def __init__(self, connector_id, token_provider=None, allow_full_drive=False):
            self.connector_id = connector_id

        def health_check(self):
            return {"ok": True, "user": {"emailAddress": "drive@example.com"}}

    monkeypatch.setattr(gdu, "GoogleDriveConnector", ProfileDrive)

    result = migrate_legacy_drive_account(repo, store)

    assert result["migrated"] is True
    assert store.get(DRIVE_SERVICE, "google_drive:drive@example.com")["refresh_token"] == "refresh"
    with repo.connect() as db:
        legacy = db.execute("SELECT auth_status FROM connector_accounts WHERE account_id=?", (DRIVE_CONNECTOR_ID,)).fetchone()
        migrated = db.execute("SELECT account_identifier,scope_json,email_address FROM connector_accounts WHERE account_id='google_drive:drive@example.com'").fetchone()
        source = db.execute("SELECT connector_id,external_id FROM source_items WHERE external_id='legacy-file'").fetchone()
        sync = db.execute("SELECT connector_id,account_id FROM sync_runs").fetchone()
    assert legacy["auth_status"] == "DISCONNECTED"
    assert migrated["account_identifier"] == "drive@example.com"
    assert "legacy-file" in migrated["scope_json"]
    assert migrated["email_address"] == "drive@example.com"
    assert source["connector_id"] == "google_drive:drive@example.com"
    assert sync["connector_id"] == "google_drive:drive@example.com"
    assert sync["account_id"] == "google_drive:drive@example.com"


def test_legacy_drive_migration_refuses_destination_with_existing_sources(tmp_path, monkeypatch):
    import app.ui.google_drive_ui as gdu
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "test-google-client-id")
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "test-google-client-secret")

    repo = MetadataRepository(tmp_path / "state.db")
    repo.initialize()
    repo.ensure_connector(DRIVE_CONNECTOR_ID, "google_drive", "Google Drive", "CONNECTED")
    repo.ensure_connector_account(DRIVE_CONNECTOR_ID, DRIVE_CONNECTOR_ID, DRIVE_ACCOUNT, "CONNECTED", "keyring:test", {})
    repo.ensure_connector("google_drive:drive@example.com", "google_drive", "Google Drive (drive@example.com)", "CONNECTED")
    repo.ensure_connector_account("google_drive:drive@example.com", "google_drive:drive@example.com", "drive@example.com", "CONNECTED", "keyring:test", {})
    with repo.connect() as db:
        db.execute("INSERT INTO source_items(source_item_id,connector_id,connector_type,external_id,display_name,mime_type,extension,processing_level,privacy_level,progressive_state) VALUES(?,?,?,?,?,?,?,?,?,?)", ("legacy-source", DRIVE_CONNECTOR_ID, "google_drive", "legacy-file", "legacy.txt", "text/plain", ".txt", "METADATA_ONLY", "LOCAL_ONLY", "METADATA_INDEXED"))
        db.execute("INSERT INTO source_items(source_item_id,connector_id,connector_type,external_id,display_name,mime_type,extension,processing_level,privacy_level,progressive_state) VALUES(?,?,?,?,?,?,?,?,?,?)", ("new-source", "google_drive:drive@example.com", "google_drive", "new-file", "new.txt", "text/plain", ".txt", "METADATA_ONLY", "LOCAL_ONLY", "METADATA_INDEXED"))
    store = MemoryStore()
    store.set(DRIVE_SERVICE, DRIVE_ACCOUNT, {"access_token": "token", "expires_at": 9999999999, "refresh_token": "refresh"})

    class ProfileDrive:
        def __init__(self, connector_id, token_provider=None, allow_full_drive=False):
            self.connector_id = connector_id

        def health_check(self):
            return {"ok": True, "user": {"emailAddress": "drive@example.com"}}

    monkeypatch.setattr(gdu, "GoogleDriveConnector", ProfileDrive)

    result = migrate_legacy_drive_account(repo, store)

    assert result["migrated"] is False
    assert "manual merge required" in result["reason"]
    with repo.connect() as db:
        assert db.execute("SELECT connector_id FROM source_items WHERE external_id='legacy-file'").fetchone()[0] == DRIVE_CONNECTOR_ID
        assert db.execute("SELECT auth_status FROM connector_accounts WHERE account_id=?", (DRIVE_CONNECTOR_ID,)).fetchone()[0] == "CONNECTED"


def test_local_root_remove_preserves_files_and_marks_scope(tmp_path):
    from app.ingestion import FolderScanner
    from app.ui.streamlit_app import remove_local_root_from_app

    root = tmp_path / "local-a"
    root.mkdir()
    file_path = root / "note.txt"
    file_path.write_text("keep me", encoding="utf-8")
    repo = MetadataRepository(tmp_path / "state.db")
    repo.initialize()
    FolderScanner(repo).scan(root)

    remove_local_root_from_app(repo, str(root))

    assert file_path.exists()
    with repo.connect() as db:
        assert db.execute("SELECT storage_hint FROM roots WHERE absolute_path=?", (str(root),)).fetchone()[0] == "REMOVED_FROM_APP"
        row = db.execute("SELECT scope_status,availability_status FROM document_sources WHERE filename='note.txt'").fetchone()
    assert row["scope_status"] == "OUT_OF_SCOPE"
    assert row["availability_status"] == "UNAVAILABLE"


def test_picker_component_uses_compact_height():
    html = Path("app/ui/drive_picker_component/index.html").read_text(encoding="utf-8")
    assert "setFrameHeight(720)" not in html
    assert "setFrameHeight(155)" not in html
    assert "CLOSED_HEIGHT = 96" in html
    assert "openHeight()" in html
    assert "Math.max(820" in html
    assert "pickerOpen ? openHeight() : CLOSED_HEIGHT" in html
    assert "setSize(" in html
    assert "MULTISELECT_ENABLED" in html
