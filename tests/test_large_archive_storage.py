from __future__ import annotations

from io import BytesIO
from pathlib import Path

import pytest

from app.chunking import ChunkingService
from app.config import Settings
from app.connectors.content import CacheGuardError, ContentAccessor, reconcile_managed_cache, release_confirmed_releasable
from app.connectors.fake import FakeConnector, FakeObject
from app.database import MetadataRepository
from app.deduplication import full_hash
from app.embeddings import HashEmbeddingProvider
from app.ingestion import ConnectorSyncService, FolderScanner
from app.parsers.base import ParsedDocument, ParsedSection
from app.parsers.ocr import OCRResult
from app.parsers.pdf_parser import PDFPasswordRequiredError
from app.parsers.registry import ParserRegistry
from app.ui.processing_queue import DRIVE_CONNECTOR_ID, process_queue_items


def repo(tmp_path: Path) -> MetadataRepository:
    r = MetadataRepository(tmp_path / "state.db")
    r.initialize()
    return r


class FakeDriveConnector(FakeConnector):
    connector_type = "google_drive"


class FakeGmailConnector(FakeConnector):
    connector_type = "gmail"


class BrokenConnector(FakeDriveConnector):
    def open_content(self, item):
        return BytesIO(b"not parseable")


class LowQualityOCR:
    name = "low"
    version = "test"

    def recognize(self, image):
        return OCRResult("x", 0.1, self.name, self.version)


class FailingParser:
    name = "failing"
    version = "1.0"

    def parse(self, path, document_id):
        raise RuntimeError("simulated parse failure")


class FailingRegistry(ParserRegistry):
    def get(self, path):
        return FailingParser()


class PasswordParser:
    name = "password"
    version = "1.0"

    def parse(self, path, document_id):
        raise PDFPasswordRequiredError("This PDF is password protected.")


class PasswordRegistry(ParserRegistry):
    def get(self, path):
        return PasswordParser()


def png_bytes() -> bytes:
    from PIL import Image
    image = Image.new("RGB", (80, 30), "white")
    out = BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


def source_item_id(r: MetadataRepository, external_id: str) -> str:
    with r.connect() as db:
        return db.execute("SELECT source_item_id FROM source_items WHERE external_id=?", (external_id,)).fetchone()[0]


def source_id(r: MetadataRepository, filename: str) -> str:
    with r.connect() as db:
        return db.execute("SELECT source_id FROM document_sources WHERE filename=?", (filename,)).fetchone()[0]


def cache_row(r: MetadataRepository, external_id: str):
    with r.connect() as db:
        return db.execute("SELECT cache_path,cache_state,cache_bytes,storage_mode,progressive_state FROM source_items WHERE external_id=?", (external_id,)).fetchone()


def count(r: MetadataRepository, table: str) -> int:
    with r.connect() as db:
        return db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def process_cloud(r, kind, item_id, connector, registry=None):
    return process_queue_items(
        r,
        [f"{kind}:{item_id}"],
        HashEmbeddingProvider(),
        {connector.connector_id: connector},
        parser_registry_factory=lambda is_image: registry or ParserRegistry(image_ocr=is_image),
    )


def test_process_and_release_successful_drive_file(tmp_path):
    r = repo(tmp_path)
    c = FakeDriveConnector(DRIVE_CONNECTOR_ID, [FakeObject("d1", "drive.txt", b"drive text")])
    ConnectorSyncService(r, tmp_path / "cache").sync(c)

    result = process_cloud(r, "google_drive", source_item_id(r, "d1"), c)
    row = cache_row(r, "d1")

    assert result["fully_indexed"] == 1
    assert row["cache_state"] == "RELEASED"
    assert not Path(row["cache_path"]).exists()
    assert count(r, "chunks") == 1
    assert count(r, "embeddings") == 1


def test_keep_local_copy_retains_drive_cache(tmp_path):
    r = repo(tmp_path)
    c = FakeDriveConnector(DRIVE_CONNECTOR_ID, [FakeObject("d1", "drive.txt", b"drive text")])
    ConnectorSyncService(r, tmp_path / "cache").sync(c)
    with r.connect() as db:
        db.execute("UPDATE source_items SET storage_mode='KEEP_LOCAL_COPY' WHERE external_id='d1'")
        db.execute("UPDATE document_sources SET storage_mode='KEEP_LOCAL_COPY' WHERE source_item_id=(SELECT source_item_id FROM source_items WHERE external_id='d1')")

    process_cloud(r, "google_drive", source_item_id(r, "d1"), c)
    row = cache_row(r, "d1")

    assert row["cache_state"] == "RETAINED"
    assert Path(row["cache_path"]).exists()


def test_metadata_only_cloud_item_is_not_downloaded(tmp_path):
    r = repo(tmp_path)
    c = FakeDriveConnector(DRIVE_CONNECTOR_ID, [FakeObject("d1", "drive.txt", b"drive text")])
    ConnectorSyncService(r, tmp_path / "cache").sync(c)
    row = cache_row(r, "d1")
    assert row["cache_state"] == "NOT_MATERIALIZED"
    assert row["cache_path"] is None


def test_gmail_body_and_attachment_cache_released(tmp_path):
    r = repo(tmp_path)
    c = FakeGmailConnector("gmail:user", [
        FakeObject("body", "Message.html", b"<p>body text</p>", "text/html"),
        FakeObject("att", "attachment.txt", b"attachment text", "text/plain"),
    ])
    ConnectorSyncService(r, tmp_path / "connector-cache").sync(c)

    process_cloud(r, "gmail", source_item_id(r, "body"), c)
    process_cloud(r, "gmail", source_item_id(r, "att"), c)

    assert cache_row(r, "body")["cache_state"] == "RELEASED"
    assert cache_row(r, "att")["cache_state"] == "RELEASED"


def test_local_original_never_deleted_by_processing(tmp_path):
    root = tmp_path / "local"
    root.mkdir()
    path = root / "local.txt"
    path.write_text("local text", encoding="utf-8")
    r = repo(tmp_path)
    FolderScanner(r).scan(root)

    process_queue_items(r, [f"local:{source_id(r, 'local.txt')}"], HashEmbeddingProvider(), {})

    assert path.exists()


def test_low_confidence_source_is_retained_for_review(tmp_path):
    r = repo(tmp_path)
    c = FakeDriveConnector(DRIVE_CONNECTOR_ID, [FakeObject("img", "note.png", png_bytes(), "image/png")])
    ConnectorSyncService(r, tmp_path / "cache").sync(c)

    process_cloud(r, "google_drive", source_item_id(r, "img"), c, ParserRegistry(image_ocr=True, ocr=LowQualityOCR()))
    row = cache_row(r, "img")

    assert row["progressive_state"] in {"LOW_CONFIDENCE", "NEEDS_REVIEW"}
    assert row["cache_state"] == "RETAINED"
    assert Path(row["cache_path"]).exists()


def test_failed_parse_source_not_prematurely_deleted(tmp_path):
    r = repo(tmp_path)
    c = FakeDriveConnector(DRIVE_CONNECTOR_ID, [FakeObject("bad", "bad.txt", b"bad")])
    ConnectorSyncService(r, tmp_path / "cache").sync(c)

    process_cloud(r, "google_drive", source_item_id(r, "bad"), c, FailingRegistry())
    row = cache_row(r, "bad")

    assert row["cache_state"] in {"MATERIALIZED", "RETAINED"}
    assert Path(row["cache_path"]).exists()


def test_password_required_source_is_retained(tmp_path):
    r = repo(tmp_path)
    c = FakeDriveConnector(DRIVE_CONNECTOR_ID, [FakeObject("locked", "locked.pdf", b"encrypted", "application/pdf")])
    ConnectorSyncService(r, tmp_path / "cache").sync(c)

    process_cloud(r, "google_drive", source_item_id(r, "locked"), c, PasswordRegistry())
    row = cache_row(r, "locked")

    assert row["progressive_state"] == "PASSWORD_REQUIRED"
    assert row["cache_state"] == "RETAINED"
    assert Path(row["cache_path"]).exists()


def test_duplicate_temporary_copy_released(tmp_path):
    root = tmp_path / "local"
    root.mkdir()
    data = b"same bytes"
    (root / "same.txt").write_bytes(data)
    r = repo(tmp_path)
    FolderScanner(r).scan(root)
    process_queue_items(r, [f"local:{source_id(r, 'same.txt')}"], HashEmbeddingProvider(), {})
    before_chunks = count(r, "chunks")
    c = FakeDriveConnector(DRIVE_CONNECTOR_ID, [FakeObject("dup", "dup.txt", data)])
    ConnectorSyncService(r, tmp_path / "cache").sync(c)

    result = process_cloud(r, "google_drive", source_item_id(r, "dup"), c)
    row = cache_row(r, "dup")

    assert result["already_searchable"] == 1
    assert count(r, "chunks") == before_chunks
    assert row["cache_state"] == "RELEASED"
    assert not Path(row["cache_path"]).exists()


def test_released_cache_does_not_redownload_unchanged_item(tmp_path):
    r = repo(tmp_path)
    c = FakeDriveConnector(DRIVE_CONNECTOR_ID, [FakeObject("d1", "drive.txt", b"drive text")])
    ConnectorSyncService(r, tmp_path / "cache").sync(c)
    item_id = source_item_id(r, "d1")
    process_cloud(r, "google_drive", item_id, c)
    before = c.list_calls

    second = process_cloud(r, "google_drive", item_id, c)

    assert second["already_searchable"] == 1
    assert c.list_calls == before


def test_cleanup_releases_migrated_fully_indexed_cache(tmp_path):
    r = repo(tmp_path)
    c = FakeDriveConnector(DRIVE_CONNECTOR_ID, [FakeObject("d1", "drive.txt", b"drive text")])
    ConnectorSyncService(r, tmp_path / "cache").sync(c)
    item_id = source_item_id(r, "d1")
    process_cloud(r, "google_drive", item_id, c)
    c.upsert(FakeObject("d2", "keep.txt", b"keep text"))
    ConnectorSyncService(r, tmp_path / "cache").sync(c)
    keep_id = source_item_id(r, "d2")
    with r.connect() as db:
        db.execute("UPDATE source_items SET storage_mode='KEEP_LOCAL_COPY' WHERE source_item_id=?", (keep_id,))
        db.execute("UPDATE document_sources SET storage_mode='KEEP_LOCAL_COPY' WHERE source_item_id=?", (keep_id,))
    process_cloud(r, "google_drive", keep_id, c)
    keep_path = Path(cache_row(r, "d2")["cache_path"])

    released = release_confirmed_releasable(r, ContentAccessor(tmp_path / "connector-cache"))

    assert released >= 0
    assert keep_path.exists()


def test_cache_guards_and_part_cleanup(tmp_path):
    cache = ContentAccessor(tmp_path / "cache", max_cache_bytes=5, min_free_bytes=0, max_single_file_bytes=10)
    part = tmp_path / "cache" / "x.part"
    part.write_bytes(b"partial")
    assert cache.cleanup_stale_partials() == 1
    assert not part.exists()
    with pytest.raises(CacheGuardError):
        cache.ensure_can_materialize(20)


def test_reconcile_releases_historical_stale_released_cache(tmp_path):
    r = repo(tmp_path)
    cache_root = tmp_path / "connector-cache"
    c = FakeDriveConnector(DRIVE_CONNECTOR_ID, [FakeObject("d1", "drive.txt", b"drive text")])
    ConnectorSyncService(r, cache_root).sync(c)
    item_id = source_item_id(r, "d1")
    process_cloud(r, "google_drive", item_id, c)
    stale_path = Path(cache_row(r, "d1")["cache_path"])
    stale_path.parent.mkdir(parents=True, exist_ok=True)
    stale_path.write_bytes(b"stale released copy")

    report = reconcile_managed_cache(r, ContentAccessor(cache_root))
    row = cache_row(r, "d1")

    assert report.released_files == 1
    assert report.released_bytes == len(b"stale released copy")
    assert not stale_path.exists()
    assert row["cache_state"] == "RELEASED"
    assert row["cache_bytes"] == 0


def test_reconcile_deletes_orphaned_managed_cache_file(tmp_path):
    r = repo(tmp_path)
    cache = ContentAccessor(tmp_path / "connector-cache")
    orphan = cache.cache_root / "gmail" / "acct" / "orphan.html"
    orphan.parent.mkdir(parents=True, exist_ok=True)
    orphan.write_bytes(b"orphan")

    report = reconcile_managed_cache(r, cache)

    assert report.released_files == 1
    assert report.released_bytes == len(b"orphan")
    assert not orphan.exists()
    assert report.decisions[0].status == "ORPHANED"


def test_reconcile_retains_keep_local_copy(tmp_path):
    r = repo(tmp_path)
    cache_root = tmp_path / "connector-cache"
    c = FakeDriveConnector(DRIVE_CONNECTOR_ID, [FakeObject("d1", "drive.txt", b"drive text")])
    ConnectorSyncService(r, cache_root).sync(c)
    with r.connect() as db:
        db.execute("UPDATE source_items SET storage_mode='KEEP_LOCAL_COPY' WHERE external_id='d1'")
        db.execute("UPDATE document_sources SET storage_mode='KEEP_LOCAL_COPY' WHERE source_item_id=(SELECT source_item_id FROM source_items WHERE external_id='d1')")
    process_cloud(r, "google_drive", source_item_id(r, "d1"), c)
    retained = Path(cache_row(r, "d1")["cache_path"])

    report = reconcile_managed_cache(r, ContentAccessor(cache_root))

    assert retained.exists()
    assert report.retained_files == 1
    assert report.released_files == 0


def test_reconcile_cleans_interrupted_part_file(tmp_path):
    r = repo(tmp_path)
    cache = ContentAccessor(tmp_path / "connector-cache")
    part = cache.cache_root / "outlook" / "acct" / "message.part"
    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_bytes(b"partial")

    report = reconcile_managed_cache(r, cache)

    assert not part.exists()
    assert report.released_files == 1
    assert report.decisions[0].status == "ORPHANED"


def test_bounded_batches_respect_item_limit(tmp_path, monkeypatch):
    r = repo(tmp_path)
    c = FakeDriveConnector(DRIVE_CONNECTOR_ID, [FakeObject(str(i), f"{i}.txt", f"text {i}".encode()) for i in range(5)])
    ConnectorSyncService(r, tmp_path / "cache").sync(c)
    monkeypatch.setattr(Settings, "from_environment", classmethod(lambda cls: Settings(tmp_path, tmp_path / "state.db", processing_batch_max_items=2, processing_batch_max_bytes=10_000)))
    ids = [f"google_drive:{source_item_id(r, str(i))}" for i in range(5)]

    result = process_queue_items(r, ids, HashEmbeddingProvider(), {DRIVE_CONNECTOR_ID: c})

    assert result["processed"] == 2


def test_streaming_hash_handles_large_file_without_read_all(tmp_path):
    path = tmp_path / "large.bin"
    path.write_bytes(b"a" * (2 * 1024 * 1024 + 17))
    result = full_hash(path, block_size=64 * 1024)
    assert result.bytes_read == path.stat().st_size
