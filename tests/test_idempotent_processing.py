from __future__ import annotations

from pathlib import Path

from app.connectors.fake import FakeConnector, FakeObject
from app.database import MetadataRepository
from app.embeddings import HashEmbeddingProvider
from app.ingestion import ConnectorSyncService, FolderScanner, PromotionService
from app.ingestion.policy import IngestionPolicy, ProcessingLevel
from app.ingestion.reindex import ChunkReindexService
from app.parsers.registry import ParserRegistry
from app.ui.processing_queue import DRIVE_CONNECTOR_ID, process_queue_items, processing_queue_rows


def repo(tmp_path: Path) -> MetadataRepository:
    r = MetadataRepository(tmp_path / "state.db")
    r.initialize()
    return r


def counts(r: MetadataRepository) -> dict[str, int]:
    with r.connect() as db:
        return {
            "parsed": db.execute("SELECT COUNT(*) FROM parsed_documents").fetchone()[0],
            "sections": db.execute("SELECT COUNT(*) FROM document_sections").fetchone()[0],
            "chunks": db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0],
            "embeddings": db.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0],
        }


def source_id_for(r: MetadataRepository, filename: str) -> str:
    with r.connect() as db:
        return db.execute("SELECT source_id FROM document_sources WHERE filename=?", (filename,)).fetchone()[0]


def source_item_id_for(r: MetadataRepository, external_id: str) -> str:
    with r.connect() as db:
        return db.execute("SELECT source_item_id FROM source_items WHERE external_id=?", (external_id,)).fetchone()[0]


class FakeDriveConnector(FakeConnector):
    connector_type = "google_drive"


class FakeGmailConnector(FakeConnector):
    connector_type = "gmail"


class OtherHashEmbeddingProvider(HashEmbeddingProvider):
    name = "local-hash-embedding-alt"
    version = "2.0"


class BumpedTextParserRegistry(ParserRegistry):
    def get(self, path: Path):
        parser = super().get(path)
        if path.suffix.lower() in {".txt", ".md", ".html"}:
            parser.version = "999.0"
        return parser


def process_local(r: MetadataRepository, source_id: str, provider=None, parser_registry=None) -> dict:
    return process_queue_items(
        r,
        [f"local:{source_id}"],
        provider or HashEmbeddingProvider(),
        {},
        parser_registry_factory=lambda _is_image: parser_registry or ParserRegistry(),
    )


def process_connector(r: MetadataRepository, kind: str, source_item_id: str, connector, provider=None, parser_registry=None) -> dict:
    return process_queue_items(
        r,
        [f"{kind}:{source_item_id}"],
        provider or HashEmbeddingProvider(),
        {connector.connector_id: connector},
        parser_registry_factory=lambda _is_image: parser_registry or ParserRegistry(),
    )


def test_repeat_process_unchanged_local_is_already_searchable(tmp_path):
    root = tmp_path / "local"
    root.mkdir()
    (root / "note.md").write_text("Debug OTP Leakage Outside Production", encoding="utf-8")
    r = repo(tmp_path)
    FolderScanner(r).scan(root)
    sid = source_id_for(r, "note.md")
    first = process_local(r, sid)
    before = counts(r)
    second = process_local(r, sid)
    after = counts(r)

    assert first["fully_indexed"] == 1
    assert second["already_searchable"] == 1
    assert second["new_chunks"] == 0
    assert second["new_embeddings"] == 0
    assert after == before


def test_repeat_process_unchanged_drive_is_already_searchable(tmp_path):
    r = repo(tmp_path)
    c = FakeDriveConnector(DRIVE_CONNECTOR_ID, [FakeObject("d1", "drive-note.txt", b"drive searchable text")])
    ConnectorSyncService(r, tmp_path / "cache").sync(c)
    item_id = source_item_id_for(r, "d1")
    process_connector(r, "google_drive", item_id, c)
    before = counts(r)
    second = process_connector(r, "google_drive", item_id, c)

    assert second["already_searchable"] == 1
    assert second["new_chunks"] == 0
    assert second["new_embeddings"] == 0
    assert counts(r) == before


def test_repeat_process_unchanged_gmail_body_is_already_searchable(tmp_path):
    r = repo(tmp_path)
    c = FakeGmailConnector("gmail:user1", [FakeObject("m1", "Message.html", b"<p>Invoice metadata body</p>", "text/html")])
    ConnectorSyncService(r, tmp_path / "connector-cache").sync(c)
    item_id = source_item_id_for(r, "m1")
    process_connector(r, "gmail", item_id, c)
    before = counts(r)
    second = process_connector(r, "gmail", item_id, c)

    assert second["already_searchable"] == 1
    assert counts(r) == before


def test_repeat_process_unchanged_gmail_attachment_is_already_searchable(tmp_path):
    r = repo(tmp_path)
    c = FakeGmailConnector("gmail:user1", [FakeObject("att1", "attachment.txt", b"attachment searchable text", "text/plain")])
    ConnectorSyncService(r, tmp_path / "connector-cache").sync(c)
    item_id = source_item_id_for(r, "att1")
    process_connector(r, "gmail", item_id, c)
    before = counts(r)
    second = process_connector(r, "gmail", item_id, c)

    assert second["already_searchable"] == 1
    assert counts(r) == before


def test_exact_duplicate_across_sources_reuses_current_canonical_without_duplicate_artifacts(tmp_path):
    root = tmp_path / "local"
    root.mkdir()
    data = b"same exact searchable content"
    (root / "local.txt").write_bytes(data)
    r = repo(tmp_path)
    FolderScanner(r).scan(root)
    process_local(r, source_id_for(r, "local.txt"))
    before = counts(r)

    c = FakeDriveConnector(DRIVE_CONNECTOR_ID, [FakeObject("dup", "cloud-copy.txt", data)])
    ConnectorSyncService(r, tmp_path / "cache").sync(c)
    result = process_connector(r, "google_drive", source_item_id_for(r, "dup"), c)
    after = counts(r)

    assert result["items"][0]["result category"] == "ALREADY_SEARCHABLE"
    assert result["new_chunks"] == 0
    assert result["new_embeddings"] == 0
    assert after == before
    with r.connect() as db:
        assert db.execute("SELECT COUNT(DISTINCT document_id) FROM document_sources WHERE availability_status='AVAILABLE'").fetchone()[0] == 1


def test_changed_local_file_reprocesses(tmp_path):
    root = tmp_path / "local"
    root.mkdir()
    path = root / "changing.md"
    path.write_text("old text", encoding="utf-8")
    r = repo(tmp_path)
    FolderScanner(r).scan(root)
    sid = source_id_for(r, "changing.md")
    process_local(r, sid)
    path.write_text("new changed text", encoding="utf-8")
    FolderScanner(r).scan(root)
    result = process_local(r, sid)

    assert result["already_searchable"] == 0
    assert result["new_chunks"] >= 1
    assert result["new_embeddings"] >= 1


def test_parser_version_bump_reprocesses(tmp_path):
    root = tmp_path / "local"
    root.mkdir()
    (root / "parser.md").write_text("parser version content", encoding="utf-8")
    r = repo(tmp_path)
    FolderScanner(r).scan(root)
    sid = source_id_for(r, "parser.md")
    process_local(r, sid)
    result = process_local(r, sid, parser_registry=BumpedTextParserRegistry())

    assert result["already_searchable"] == 0
    assert result["new_chunks"] >= 1
    with r.connect() as db:
        assert db.execute("SELECT parser_version FROM parsed_documents").fetchone()[0] == "999.0"


def test_embedding_model_change_creates_current_embeddings(tmp_path):
    root = tmp_path / "local"
    root.mkdir()
    (root / "embed.md").write_text("embedding model content", encoding="utf-8")
    r = repo(tmp_path)
    FolderScanner(r).scan(root)
    sid = source_id_for(r, "embed.md")
    process_local(r, sid, HashEmbeddingProvider())
    result = process_local(r, sid, OtherHashEmbeddingProvider())

    assert result["already_searchable"] == 0
    assert result["new_embeddings"] >= 1
    with r.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM embeddings WHERE model_name=?", (OtherHashEmbeddingProvider.name,)).fetchone()[0] >= 1


def test_processing_queue_shows_indexed_as_not_ready(tmp_path):
    root = tmp_path / "local"
    root.mkdir()
    (root / "indexed.md").write_text("already searchable", encoding="utf-8")
    r = repo(tmp_path)
    FolderScanner(r).scan(root)
    process_local(r, source_id_for(r, "indexed.md"))

    rows = processing_queue_rows(r, "Local", include_indexed=True)

    indexed = [row for row in rows if row["filename"] == "indexed.md"][0]
    assert indexed["display_status"] == "Searchable"
    assert indexed["status"] != "Ready"
    assert indexed["reason"] == "Already searchable."


def test_chunker_1_0_document_detected_as_stale_and_reindexed(tmp_path):
    root = tmp_path / "local"
    root.mkdir()
    (root / "stale.md").write_text("Course Workload Expectations\n\nStudents spend minimum 12 hours/week.", encoding="utf-8")
    r = repo(tmp_path)
    FolderScanner(r).scan(root)
    process_local(r, source_id_for(r, "stale.md"))
    with r.connect() as db:
        db.execute("UPDATE chunks SET chunker_version='1.0:max1200:overlap150:ocr0.55'")

    service = ChunkReindexService(r, HashEmbeddingProvider())
    inventory = service.inventory()
    result = service.run()

    assert inventory.requiring_reindex == 1
    assert result["documents_migrated"] == 1
    assert result["original_source_files_reopened"] == 0
    assert result["cloud_source_bytes_downloaded"] == 0
    with r.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM chunks WHERE chunker_version LIKE '1.1:%'").fetchone()[0] >= 1
        assert db.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0] == db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        assert db.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0] == db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]


def test_chunker_1_1_document_skipped_on_reindex(tmp_path):
    root = tmp_path / "local"
    root.mkdir()
    (root / "current.md").write_text("current chunker searchable text", encoding="utf-8")
    r = repo(tmp_path)
    FolderScanner(r).scan(root)
    process_local(r, source_id_for(r, "current.md"))

    result = ChunkReindexService(r, HashEmbeddingProvider()).run()

    assert result["documents_migrated"] == 0
    assert result["documents_skipped"] == 0


def test_chunker_reindex_is_idempotent_and_replaces_old_artifacts(tmp_path):
    root = tmp_path / "local"
    root.mkdir()
    (root / "replace.md").write_text("Heading\n\nBody text for replacement without duplicate artifacts.", encoding="utf-8")
    r = repo(tmp_path)
    FolderScanner(r).scan(root)
    process_local(r, source_id_for(r, "replace.md"))
    with r.connect() as db:
        old_chunks = db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        db.execute("UPDATE chunks SET chunker_version='1.0:max1200:overlap150:ocr0.55'")

    service = ChunkReindexService(r, HashEmbeddingProvider())
    first = service.run()
    second = service.run()

    assert first["documents_migrated"] == 1
    assert second["documents_migrated"] == 0
    assert second["new_chunks"] == 0
    assert second["new_embeddings"] == 0
    with r.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] <= old_chunks
        assert db.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0] == db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]


def test_failed_chunker_reindex_preserves_old_searchable_version(tmp_path):
    root = tmp_path / "local"
    root.mkdir()
    (root / "keep.md").write_text("keep old searchable text", encoding="utf-8")
    r = repo(tmp_path)
    FolderScanner(r).scan(root)
    process_local(r, source_id_for(r, "keep.md"))
    with r.connect() as db:
        db.execute("UPDATE chunks SET chunker_version='1.0:max1200:overlap150:ocr0.55'")
        before_text = db.execute("SELECT text FROM chunks").fetchone()[0]

    class FailingProvider(HashEmbeddingProvider):
        def encode(self, texts):
            raise RuntimeError("embedding unavailable")

    result = ChunkReindexService(r, FailingProvider()).run()

    assert result["documents_failed"] == 1
    with r.connect() as db:
        assert db.execute("SELECT text FROM chunks").fetchone()[0] == before_text
        assert db.execute("SELECT chunker_version FROM chunks").fetchone()[0].startswith("1.0")


def test_cloud_cache_released_item_reindexes_from_parsed_text_without_download(tmp_path):
    r = repo(tmp_path)
    c = FakeDriveConnector(DRIVE_CONNECTOR_ID, [FakeObject("d1", "cloud.md", b"cloud parsed durable text")])
    ConnectorSyncService(r, tmp_path / "cache").sync(c)
    item_id = source_item_id_for(r, "d1")
    process_connector(r, "google_drive", item_id, c)
    with r.connect() as db:
        db.execute("UPDATE chunks SET chunker_version='1.0:max1200:overlap150:ocr0.55'")
        db.execute("UPDATE source_items SET cache_path=NULL,cache_state='RELEASED',cache_bytes=0")
        db.execute("UPDATE document_sources SET cache_path=NULL,cache_state='RELEASED',cache_bytes=0")

    result = ChunkReindexService(r, HashEmbeddingProvider()).run()

    assert result["documents_migrated"] == 1
    assert result["cloud_source_bytes_downloaded"] == 0
    with r.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM chunks WHERE text LIKE '%cloud parsed durable text%'").fetchone()[0] == 1
