from __future__ import annotations

from pathlib import Path

import pytest

from app.database import MetadataRepository
from app.embeddings import HashEmbeddingProvider
from app.ingestion import FolderScanner
from app.ingestion.file_availability import (
    AVAILABLE_LOCAL,
    ONLINE_ONLY,
    FileAvailability,
    FileAvailabilityProvider,
    HydrationError,
    HydrationTimeout,
    InsufficientDiskForHydration,
    MacICloudAvailabilityProvider,
    WindowsICloudAvailabilityProvider,
    discover_icloud_drive_paths,
    provider_name_for_path,
)
from app.ui.processing_queue import process_queue_items, processing_queue_rows


def repo(tmp_path: Path) -> MetadataRepository:
    r = MetadataRepository(tmp_path / "state.db")
    r.initialize()
    return r


class MockAvailabilityProvider(FileAvailabilityProvider):
    def __init__(self, status: str = AVAILABLE_LOCAL, hydrate_to: str = AVAILABLE_LOCAL, error: Exception | None = None) -> None:
        self.status = status
        self.hydrate_to = hydrate_to
        self.error = error
        self.ensure_calls = 0

    def get_availability(self, path: Path) -> FileAvailability:
        return FileAvailability(self.status, source_label="Local / iCloud", provider="icloud", reason="mock")

    def ensure_available(self, path: Path, estimated_size: int | None = None, timeout_seconds: float = 60.0) -> FileAvailability:
        self.ensure_calls += 1
        if self.error:
            raise self.error
        self.status = self.hydrate_to
        return FileAvailability(self.hydrate_to, source_label="Local / iCloud", provider="icloud")


def source_row(r: MetadataRepository):
    with r.connect() as db:
        return db.execute("SELECT * FROM document_sources").fetchone()


def test_icloud_online_only_scan_is_metadata_first_and_does_not_hash(tmp_path):
    root = tmp_path / "iCloud Drive"
    root.mkdir()
    (root / "note.md").write_text("cloud placeholder metadata", encoding="utf-8")
    r = repo(tmp_path)
    scanner = FolderScanner(r, availability_provider=MockAvailabilityProvider(ONLINE_ONLY))

    metrics = scanner.scan(root)
    row = source_row(r)

    assert metrics.files_seen == 1
    assert metrics.partial_hash_files == 0
    assert metrics.full_hash_files == 0
    assert row["availability_status"] == ONLINE_ONLY
    assert row["source_location"] == "Local / iCloud"
    with r.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM processing_jobs").fetchone()[0] == 0


def test_icloud_online_only_file_hydrates_only_when_explicitly_processed(tmp_path):
    root = tmp_path / "iCloud Drive"
    root.mkdir()
    path = root / "note.md"
    path.write_text("icloud text that becomes searchable", encoding="utf-8")
    provider = MockAvailabilityProvider(ONLINE_ONLY)
    r = repo(tmp_path)
    FolderScanner(r, availability_provider=provider).scan(root)

    queue_id = processing_queue_rows(r, "Local")[0]["queue_id"]
    report = process_queue_items(r, [queue_id], HashEmbeddingProvider(), availability_provider=provider)

    assert provider.ensure_calls == 1
    assert report["fully_indexed"] == 1
    assert path.exists()
    with r.connect() as db:
        row = db.execute("SELECT availability_status,progressive_state,storage_mode FROM document_sources").fetchone()
        assert row["availability_status"] == AVAILABLE_LOCAL
        assert row["progressive_state"] == "FULLY_INDEXED"
        assert row["storage_mode"] == "KEEP_IN_PLACE"


def test_icloud_hydration_timeout_is_retryable_incomplete(tmp_path):
    root = tmp_path / "iCloud Drive"
    root.mkdir()
    (root / "slow.md").write_text("slow", encoding="utf-8")
    provider = MockAvailabilityProvider(ONLINE_ONLY, error=HydrationTimeout("Waiting for iCloud download"))
    r = repo(tmp_path)
    FolderScanner(r, availability_provider=provider).scan(root)

    queue_id = processing_queue_rows(r, "Local")[0]["queue_id"]
    report = process_queue_items(r, [queue_id], HashEmbeddingProvider(), availability_provider=provider)

    assert report["incomplete"] == 1
    assert report["failed"] == 0
    assert "Waiting for iCloud download" in report["items"][0]["reason"]
    assert source_row(r)["availability_status"] == "WAITING_FOR_DOWNLOAD"


def test_icloud_insufficient_disk_does_not_process_or_fail_generically(tmp_path):
    root = tmp_path / "iCloud Drive"
    root.mkdir()
    (root / "large.md").write_text("large", encoding="utf-8")
    provider = MockAvailabilityProvider(ONLINE_ONLY, error=InsufficientDiskForHydration("Not enough free disk space to download this iCloud file safely."))
    r = repo(tmp_path)
    FolderScanner(r, availability_provider=provider).scan(root)

    queue_id = processing_queue_rows(r, "Local")[0]["queue_id"]
    report = process_queue_items(r, [queue_id], HashEmbeddingProvider(), availability_provider=provider)

    assert report["incomplete"] == 1
    assert report["failed"] == 0
    assert "Not enough free disk space" in report["items"][0]["reason"]
    with r.connect() as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunks'").fetchone():
            assert db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 0


def test_available_local_file_processes_when_other_icloud_file_waits(tmp_path):
    root = tmp_path / "iCloud Drive"
    root.mkdir()
    (root / "local.md").write_text("available local", encoding="utf-8")
    (root / "remote.md").write_text("remote local", encoding="utf-8")
    statuses = {"local.md": AVAILABLE_LOCAL, "remote.md": ONLINE_ONLY}

    class MixedProvider(FileAvailabilityProvider):
        def get_availability(self, path: Path) -> FileAvailability:
            return FileAvailability(statuses[path.name], "Local / iCloud", "icloud")

        def ensure_available(self, path: Path, estimated_size: int | None = None, timeout_seconds: float = 60.0) -> FileAvailability:
            raise HydrationError("No internet")

    r = repo(tmp_path)
    FolderScanner(r, availability_provider=MixedProvider()).scan(root)
    ids = [row["queue_id"] for row in processing_queue_rows(r, "Local")]

    report = process_queue_items(r, ids, HashEmbeddingProvider(), availability_provider=MixedProvider())

    assert report["fully_indexed"] == 1
    assert report["incomplete"] == 1
    assert report["failed"] == 0


def test_provider_detects_windows_and_macos_icloud_paths():
    assert provider_name_for_path(Path(r"C:\Users\me\iCloud Drive\Finance")) == "icloud"
    assert provider_name_for_path(Path("/Users/me/Library/Mobile Documents/com~apple~CloudDocs/Finance")) == "icloud"


def test_windows_placeholder_attributes_mark_online_only(tmp_path):
    class Provider(WindowsICloudAvailabilityProvider):
        def _attributes(self, path: Path) -> int | None:
            return self.FILE_ATTRIBUTE_OFFLINE | self.FILE_ATTRIBUTE_UNPINNED

    path = tmp_path / "paper.pdf"
    path.write_text("placeholder", encoding="utf-8")
    assert Provider().get_availability(path).status == ONLINE_ONLY


def test_macos_icloud_placeholder_file_marks_online_only(tmp_path):
    path = tmp_path / "paper.pdf.icloud"
    path.write_text("", encoding="utf-8")
    assert MacICloudAvailabilityProvider().get_availability(path).status == ONLINE_ONLY


def test_icloud_duplicate_reuses_existing_local_canonical_index(tmp_path):
    local = tmp_path / "local"
    cloud = tmp_path / "iCloud Drive"
    local.mkdir()
    cloud.mkdir()
    data = "same exact content"
    (local / "same.md").write_text(data, encoding="utf-8")
    (cloud / "same-copy.md").write_text(data, encoding="utf-8")
    r = repo(tmp_path)
    FolderScanner(r).scan(local)
    local_id = processing_queue_rows(r, "Local")[0]["queue_id"]
    first = process_queue_items(r, [local_id], HashEmbeddingProvider())
    FolderScanner(r, availability_provider=MockAvailabilityProvider(ONLINE_ONLY)).scan(cloud)
    cloud_id = [row["queue_id"] for row in processing_queue_rows(r, "Local") if "same-copy" in row["filename"]][0]

    second = process_queue_items(r, [cloud_id], HashEmbeddingProvider(), availability_provider=MockAvailabilityProvider(ONLINE_ONLY))

    assert first["fully_indexed"] == 1
    assert second["already_searchable"] == 1 or second["fully_indexed"] == 1
    with r.connect() as db:
        assert db.execute("SELECT COUNT(DISTINCT document_id) FROM document_sources WHERE availability_status='AVAILABLE'").fetchone()[0] == 1


def test_readding_removed_local_root_reactivates_inventory(tmp_path):
    from app.ui.streamlit_app import remove_local_root_from_app

    root = tmp_path / "second"
    root.mkdir()
    (root / "note.md").write_text("second root metadata", encoding="utf-8")
    r = repo(tmp_path)
    FolderScanner(r).scan(root)

    remove_local_root_from_app(r, str(root.resolve()))
    with r.connect() as db:
        assert db.execute("SELECT storage_hint FROM roots").fetchone()[0] == "REMOVED_FROM_APP"
        assert db.execute("SELECT scope_status FROM document_sources").fetchone()[0] == "OUT_OF_SCOPE"

    FolderScanner(r).scan(root, "local SSD/NVMe")

    with r.connect() as db:
        root_row = db.execute("SELECT storage_hint FROM roots").fetchone()
        source = db.execute("SELECT availability_status,scope_status FROM document_sources WHERE filename='note.md'").fetchone()
    assert root_row["storage_hint"] == "local SSD/NVMe"
    assert source["availability_status"] == AVAILABLE_LOCAL
    assert source["scope_status"] == "ACTIVE_SCOPE"


def test_dashboard_inventory_includes_two_active_local_roots(tmp_path, monkeypatch):
    import app.ui.streamlit_app as app_ui

    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    (first / "one.md").write_text("one", encoding="utf-8")
    (second / "two.md").write_text("two", encoding="utf-8")
    r = repo(tmp_path)
    FolderScanner(r).scan(first)
    FolderScanner(r).scan(second)
    monkeypatch.setattr(app_ui, "repository", r)

    rows = app_ui._local_inventory_rows()

    assert {row["Filename"] for row in rows} == {"one.md", "two.md"}
    assert {Path(row["Root"]).name for row in rows} == {"first", "second"}


def test_discover_icloud_drive_paths_checks_known_local_candidates(tmp_path, monkeypatch):
    home = tmp_path / "home"
    icloud = home / "iCloudDrive"
    icloud.mkdir(parents=True)
    env_icloud = tmp_path / "env-iCloud"
    env_icloud.mkdir()
    monkeypatch.setenv("ICLOUDDRIVE", str(env_icloud))

    paths = discover_icloud_drive_paths(home)

    assert env_icloud.resolve() in paths
    assert icloud.resolve() in paths
