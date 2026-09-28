from __future__ import annotations

from app.connectors.fake import FakeConnector, FakeObject
from app.database import MetadataRepository
from app.embeddings import HashEmbeddingProvider
from app.ingestion import ConnectorSyncService, FolderScanner, MetadataSearchService, PromotionService
from app.ingestion.policy import IngestionPolicy, PolicyEngine, PolicyRule, ProcessingBudget, ProcessingLevel, PrivacyLevel
from app.parsers.registry import ParserRegistry
from app.parsers.ocr import OCRResult, classify_ocr_state, quality_pass


def png_bytes() -> bytes:
    from io import BytesIO
    from PIL import Image
    image = Image.new("RGB", (80, 30), "white")
    data = BytesIO()
    image.save(data, format="PNG")
    return data.getvalue()


def pdf_bytes(text: str = "PDF progressive indexing sample") -> bytes:
    import fitz
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), text)
    data = doc.tobytes()
    doc.close()
    return data


class StubOCR:
    name = "stub-ocr"
    version = "test"

    def __init__(self, text="How to combine text and image in eLearning design", confidence=0.91):
        self.text = text
        self.confidence = confidence

    def recognize(self, image):
        return OCRResult(self.text, self.confidence, self.name, self.version)


def repo(tmp_path):
    r = MetadataRepository(tmp_path / "state.db")
    r.initialize()
    return r


def count(r, sql):
    with r.connect() as db:
        for table in ("embeddings","chunks","document_sections","parsed_documents"):
            if f" from {table}" in sql.lower() and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone() is None:
                return 0
        return db.execute(sql).fetchone()[0]


def test_folder_override_metadata_only_wins_over_global_full_index():
    item = FakeConnector(objects=[FakeObject("1", "Photos/IMG_1.jpg", b"photo")]).get_item_metadata("1")
    policy = IngestionPolicy(
        processing_level=ProcessingLevel.FULL_INDEX,
        folder_rules=[PolicyRule("photos metadata", processing_level=ProcessingLevel.METADATA_ONLY, folder_prefix="Photos")],
    )
    decision = PolicyEngine(policy).evaluate(item)
    assert decision.processing_level == ProcessingLevel.METADATA_ONLY
    assert decision.matched_rule == "photos metadata"
    assert not decision.requires_content_download


def test_do_not_process_never_downloads_or_queues_parse(tmp_path):
    r = repo(tmp_path)
    c = FakeConnector(objects=[FakeObject("secret", "Passwords/export.txt", b"secret")])
    policy = IngestionPolicy(folder_rules=[PolicyRule("passwords", privacy_level=PrivacyLevel.DO_NOT_PROCESS, folder_prefix="Passwords")])
    metrics = ConnectorSyncService(r, tmp_path / "cache", policy).sync(c)
    assert metrics.bytes_downloaded == 0
    assert count(r, "select count(*) from processing_jobs") == 0
    with r.connect() as db:
        row = db.execute("select privacy_level,processing_level from source_items").fetchone()
    assert row["privacy_level"] == "DO_NOT_PROCESS"
    assert row["processing_level"] == "IGNORE"


def test_metadata_only_cloud_item_searchable_without_download_or_embeddings(tmp_path):
    r = repo(tmp_path)
    c = FakeConnector(objects=[FakeObject("drive1", "Investments/statement_2019.pdf", b"pdf bytes", "application/pdf")])
    metrics = ConnectorSyncService(r, tmp_path / "cache").sync(c)
    assert metrics.bytes_downloaded == 0
    assert count(r, "select count(*) from processing_jobs") == 0
    assert count(r, "select count(*) from embeddings") == 0
    results = MetadataSearchService(r).search("statement_2019", 5)
    assert results and results[0]["display_name"] == "Investments/statement_2019.pdf"


def test_promotion_downloads_one_item_and_queues_parse(tmp_path):
    r = repo(tmp_path)
    c = FakeConnector(objects=[FakeObject("pdf1", "paper.pdf", b"%PDF not really", "application/pdf")])
    ConnectorSyncService(r, tmp_path / "cache").sync(c)
    with r.connect() as db:
        source_item_id = db.execute("select source_item_id from source_items").fetchone()[0]
    result = PromotionService(r, tmp_path / "cache").promote_source_item(c, source_item_id, "FULL_INDEX")
    assert result["downloaded"] is True
    assert count(r, "select count(*) from processing_jobs") == 1


def test_duplicate_promotion_reuses_existing_canonical_document(tmp_path):
    root = tmp_path / "local"
    root.mkdir()
    data = b"duplicate content"
    (root / "statement.pdf").write_bytes(data)
    r = repo(tmp_path)
    FolderScanner(r).scan(root)
    c = FakeConnector(objects=[FakeObject("g1", "statement-final.pdf", data, "application/pdf")])
    ConnectorSyncService(r, tmp_path / "cache").sync(c)
    with r.connect() as db:
        source_item_id = db.execute("select source_item_id from source_items").fetchone()[0]
    PromotionService(r, tmp_path / "cache").promote_source_item(c, source_item_id, "FULL_INDEX")
    assert count(r, "select count(distinct document_id) from document_sources where availability_status='AVAILABLE'") == 1


def test_privacy_filter_excludes_local_only_from_cloud_retrieval(tmp_path):
    from app.chunking import ChunkingService
    from app.embeddings import EmbeddingService
    from app.parsers.service import ParseWorker
    from app.retrieval import HybridRetriever

    r = repo(tmp_path)
    c = FakeConnector(objects=[
        FakeObject("local", "local.txt", b"alpha local only"),
        FakeObject("cloud", "cloud.txt", b"beta cloud allowed"),
    ])
    policy = IngestionPolicy(
        item_overrides={
            "fake:test:local": PolicyRule("local item", ProcessingLevel.FULL_INDEX, PrivacyLevel.LOCAL_ONLY),
            "fake:test:cloud": PolicyRule("cloud item", ProcessingLevel.FULL_INDEX, PrivacyLevel.CLOUD_ALLOWED),
        }
    )
    ConnectorSyncService(r, tmp_path / "cache", policy).sync(c)
    ParseWorker(r, ParserRegistry()).run(10)
    ChunkingService(r).run()
    provider = HashEmbeddingProvider()
    EmbeddingService(r, provider).run()
    retriever = HybridRetriever(r, provider)
    assert any(x.filename == "local.txt" for x in retriever.search("alpha", 5))
    assert not any(x.filename == "local.txt" for x in retriever.search("alpha", 5, cloud_allowed_only=True))
    assert any(x.filename == "cloud.txt" for x in retriever.search("beta", 5, cloud_allowed_only=True))


def test_deferred_format_is_metadata_indexed_not_failed(tmp_path):
    r = repo(tmp_path)
    c = FakeConnector(objects=[FakeObject("heic", "IMG_1.heic", b"image")])
    ConnectorSyncService(r, tmp_path / "cache", IngestionPolicy(processing_level=ProcessingLevel.FULL_INDEX)).sync(c)
    with r.connect() as db:
        row = db.execute("select support_status,progressive_state from document_sources").fetchone()
    assert row["support_status"] == "DEFERRED"
    assert row["progressive_state"] == "DEFERRED"


def test_do_not_process_promotion_is_blocked_without_download(tmp_path):
    r = repo(tmp_path)
    c = FakeConnector(objects=[FakeObject("secret", "secret.pdf", b"secret")])
    policy = IngestionPolicy(item_overrides={"fake:test:secret": PolicyRule("secret", ProcessingLevel.IGNORE, PrivacyLevel.DO_NOT_PROCESS)})
    ConnectorSyncService(r, tmp_path / "cache", policy).sync(c)
    with r.connect() as db:
        source_item_id = db.execute("select source_item_id from source_items").fetchone()[0]
    result = PromotionService(r, tmp_path / "cache").promote_source_item(c, source_item_id, "FULL_INDEX")
    assert result["promoted"] is False
    assert result["downloaded"] is False
    assert count(r, "select count(*) from processing_jobs") == 0


def test_budget_pause_does_not_duplicate_source_items_on_resume(tmp_path):
    r = repo(tmp_path)
    c = FakeConnector(objects=[FakeObject(str(i), f"file-{i}.txt", f"text {i}".encode()) for i in range(7)])
    policy = IngestionPolicy(processing_level=ProcessingLevel.METADATA_ONLY)
    service = ConnectorSyncService(r, tmp_path / "cache", policy, ProcessingBudget(max_files_per_sync=5))
    first = service.sync(c)
    second = service.sync(c)
    assert first.status == "PAUSED"
    assert first.paused_reason == "max files per sync reached"
    assert second.status == "COMPLETE"
    assert count(r, "select count(*) from source_items") == 7


def test_removed_connector_selection_is_out_of_scope_not_deleted(tmp_path):
    r = repo(tmp_path)
    c = FakeConnector(objects=[
        FakeObject("keep", "keep.pdf", b"keep", "application/pdf"),
        FakeObject("remove", "remove.pdf", b"remove", "application/pdf"),
    ])
    ConnectorSyncService(r, tmp_path / "cache").sync(c)
    r.ensure_connector_account("fake:test", "fake:test", "default", "CONNECTED", "keyring:test", {})
    r.update_connector_scope("fake:test", {"file_ids": ["keep"], "folder_ids": []})
    with r.connect() as db:
        rows={row["external_id"]: row for row in db.execute("SELECT external_id,scope_status FROM source_items").fetchall()}
        docs={row["filename"]: row for row in db.execute("SELECT filename,scope_status,availability_status FROM document_sources").fetchall()}
    assert rows["keep"]["scope_status"] == "ACTIVE_SCOPE"
    assert rows["remove"]["scope_status"] == "OUT_OF_SCOPE"
    assert docs["remove.pdf"]["availability_status"] == "AVAILABLE"
    assert docs["remove.pdf"]["scope_status"] == "OUT_OF_SCOPE"


def test_promote_source_item_embeds_only_promoted_document(tmp_path):
    from app.embeddings import EmbeddingService
    from app.parsers.service import ParseWorker
    from app.retrieval import HybridRetriever

    r = repo(tmp_path)
    c = FakeConnector(objects=[
        FakeObject("one", "one.txt", b"alpha one"),
        FakeObject("two", "two.txt", b"beta two"),
    ])
    policy = IngestionPolicy(processing_level=ProcessingLevel.FULL_INDEX)
    ConnectorSyncService(r, tmp_path / "cache", policy).sync(c)
    ParseWorker(r, ParserRegistry()).run(10)
    from app.chunking import ChunkingService
    ChunkingService(r).run()
    provider = HashEmbeddingProvider()
    with r.connect() as db:
        db.execute("DELETE FROM embeddings")
        source_item_id = db.execute("SELECT source_item_id FROM source_items WHERE external_id='one'").fetchone()[0]
    result = PromotionService(r, tmp_path / "cache").promote_source_item(c, source_item_id, "FULL_INDEX", ParserRegistry(), provider)
    with r.connect() as db:
        embedded_docs = db.execute("""SELECT COUNT(DISTINCT c.document_id) FROM embeddings e JOIN chunks c USING(chunk_id)""").fetchone()[0]
        target_embeddings = db.execute("""SELECT COUNT(*) FROM embeddings e JOIN chunks c USING(chunk_id) WHERE c.document_id=?""",(result["document_id"],)).fetchone()[0]
    assert embedded_docs == 1
    assert target_embeddings == result["embedded"]


def test_drive_image_without_ocr_opt_in_remains_unprocessed(tmp_path):
    r = repo(tmp_path)
    c = FakeConnector(objects=[FakeObject("img", "slide.png", png_bytes(), "image/png")])
    ConnectorSyncService(r, tmp_path / "cache").sync(c)
    with r.connect() as db:
        source_item_id = db.execute("SELECT source_item_id FROM source_items").fetchone()[0]
    result = PromotionService(r, tmp_path / "cache").promote_source_item(c, source_item_id, "FULL_INDEX")
    assert result["promoted"] is False
    assert result["downloaded"] is False
    assert count(r, "select count(*) from document_sections") == 0
    assert count(r, "select count(*) from chunks") == 0


def test_drive_image_metadata_only_promoted_with_ocr(tmp_path):
    r = repo(tmp_path)
    c = FakeConnector(objects=[FakeObject("img", "slide.png", png_bytes(), "image/png")])
    ConnectorSyncService(r, tmp_path / "cache").sync(c)
    with r.connect() as db:
        source_item_id = db.execute("SELECT source_item_id FROM source_items").fetchone()[0]
    provider = HashEmbeddingProvider()
    result = PromotionService(r, tmp_path / "cache").promote_source_item(c, source_item_id, "FULL_INDEX", ParserRegistry(image_ocr=True, ocr=StubOCR()), provider, image_ocr_enabled=True)
    assert result["downloaded"] is True
    assert result["parsed"] == 1
    assert result["chunks"] == 1
    assert result["embedded"] == 1
    with r.connect() as db:
        section = db.execute("SELECT ocr_provider,ocr_state,cleaned_text FROM document_sections").fetchone()
        chunk = db.execute("SELECT source_item_id,ocr_provider,ocr_state,privacy_level FROM chunks").fetchone()
        source = db.execute("SELECT processing_level,progressive_state FROM source_items").fetchone()
    assert section["ocr_provider"] == "stub-ocr"
    assert section["ocr_state"] in ("HIGH_CONFIDENCE", "MEDIUM_CONFIDENCE")
    assert "combine text and image" in section["cleaned_text"]
    assert chunk["source_item_id"] == source_item_id
    assert chunk["ocr_provider"] == "stub-ocr"
    assert chunk["privacy_level"] == "LOCAL_ONLY"
    assert source["processing_level"] == "FULL_INDEX"
    assert source["progressive_state"] == "FULLY_INDEXED"


def test_image_per_file_counts_ignore_unrelated_document(tmp_path):
    from app.chunking import ChunkingService
    from app.embeddings import EmbeddingService
    from app.parsers.service import ParseWorker
    from app.ui.google_drive_ui import _drive_processing_counts

    r = repo(tmp_path)
    c = FakeConnector(objects=[
        FakeObject("txt", "notes.txt", b"alpha unrelated text"),
        FakeObject("img", "slide.png", png_bytes(), "image/png"),
    ])
    ConnectorSyncService(r, tmp_path / "cache", IngestionPolicy(processing_level=ProcessingLevel.FULL_INDEX)).sync(c)
    ParseWorker(r, ParserRegistry()).run(10)
    ChunkingService(r).run()
    EmbeddingService(r, HashEmbeddingProvider()).run()
    with r.connect() as db:
        db.execute("UPDATE source_items SET processing_level='METADATA_ONLY',progressive_state='METADATA_INDEXED' WHERE external_id='img'")
        db.execute("UPDATE document_sources SET processing_level='METADATA_ONLY',progressive_state='METADATA_INDEXED' WHERE source_item_id=(SELECT source_item_id FROM source_items WHERE external_id='img')")
        source_item_id = db.execute("SELECT source_item_id FROM source_items WHERE external_id='img'").fetchone()[0]
    result = PromotionService(r, tmp_path / "cache").promote_source_item(c, source_item_id, "FULL_INDEX", ParserRegistry(image_ocr=True, ocr=StubOCR()), HashEmbeddingProvider(), image_ocr_enabled=True)
    counts = _drive_processing_counts(r, source_item_id)
    assert counts["target_chunks"] == result["chunks"]
    assert counts["target_embeddings"] == result["embedded"]
    assert result["chunks"] == 1
    assert result["embedded"] == 1


def test_one_character_high_confidence_ocr_is_rejected():
    result = OCRResult("6", 0.96)
    assert result.state in ("LOW_CONFIDENCE", "NEEDS_REVIEW")
    assert not quality_pass(result.text, result.quality_score)


def test_valid_short_image_text_can_pass_quality_gate():
    result = OCRResult("How to combine text and image in eLearning design", 0.90)
    assert result.usable
    assert classify_ocr_state(result.text, result.quality_score) in ("HIGH_CONFIDENCE", "MEDIUM_CONFIDENCE")


def test_low_quality_image_ocr_creates_no_trusted_chunks_or_embeddings(tmp_path):
    r = repo(tmp_path)
    c = FakeConnector(objects=[FakeObject("img", "slide.png", png_bytes(), "image/png")])
    ConnectorSyncService(r, tmp_path / "cache").sync(c)
    with r.connect() as db:
        source_item_id = db.execute("SELECT source_item_id FROM source_items").fetchone()[0]
    result = PromotionService(r, tmp_path / "cache").promote_source_item(c, source_item_id, "FULL_INDEX", ParserRegistry(image_ocr=True, ocr=StubOCR("6", 0.96)), HashEmbeddingProvider(), image_ocr_enabled=True)
    assert result["parsed"] == 1
    assert result["chunks"] == 0
    assert result["embedded"] == 0
    with r.connect() as db:
        section = db.execute("SELECT ocr_raw_text,ocr_state FROM document_sections").fetchone()
        source = db.execute("SELECT progressive_state FROM source_items").fetchone()
    assert section["ocr_raw_text"] == "6"
    assert section["ocr_state"] in ("LOW_CONFIDENCE", "NEEDS_REVIEW")
    assert source["progressive_state"] in ("LOW_CONFIDENCE", "NEEDS_REVIEW")


def test_duplicate_image_promotion_reuses_existing_canonical_document(tmp_path):
    data = png_bytes()
    root = tmp_path / "local"
    root.mkdir()
    (root / "local.png").write_bytes(data)
    r = repo(tmp_path)
    FolderScanner(r).scan(root)
    c = FakeConnector(objects=[FakeObject("img", "drive.png", data, "image/png")])
    ConnectorSyncService(r, tmp_path / "cache").sync(c)
    with r.connect() as db:
        source_item_id = db.execute("SELECT source_item_id FROM source_items").fetchone()[0]
    result = PromotionService(r, tmp_path / "cache").promote_source_item(c, source_item_id, "FULL_INDEX", ParserRegistry(image_ocr=True, ocr=StubOCR()), HashEmbeddingProvider(), image_ocr_enabled=True)
    assert result["canonical_status"] == "EXISTING_CANONICAL_REUSED"
    assert count(r, "select count(distinct document_id) from document_sources where availability_status='AVAILABLE'") == 1


def test_processing_queue_shows_only_eligible_active_selected_items(tmp_path):
    from app.ui.google_drive_ui import DRIVE_CONNECTOR_ID, _drive_processing_queue_rows

    r = repo(tmp_path)
    class FakeDrive(FakeConnector):
        connector_type = "google_drive"

    c = FakeDrive(connector_id=DRIVE_CONNECTOR_ID, objects=[
        FakeObject("pdf", "ready.pdf", pdf_bytes(), "application/pdf"),
        FakeObject("img", "ready.png", png_bytes(), "image/png"),
        FakeObject("old", "old.pdf", pdf_bytes("old"), "application/pdf"),
        FakeObject("mov", "movie.mov", b"movie", "video/quicktime"),
    ])
    ConnectorSyncService(r, tmp_path / "cache").sync(c)
    r.ensure_connector_account("google_drive:default", DRIVE_CONNECTOR_ID, "default", "CONNECTED", "keyring:test", {})
    r.update_connector_scope("google_drive:default", {"file_ids": ["pdf", "img", "mov"], "folder_ids": []})
    with r.connect() as db:
        db.execute("UPDATE source_items SET processing_level='FULL_INDEX',progressive_state='FULLY_INDEXED' WHERE external_id='old'")
    rows = _drive_processing_queue_rows(r)
    assert {row["filename"] for row in rows} == {"ready.png", "ready.pdf"}
    assert {row["ocr_needed"] for row in rows} == {"yes", "selective"}


def test_process_selected_batch_reports_per_run_counts_only(tmp_path):
    from app.ui.google_drive_ui import DRIVE_CONNECTOR_ID, _process_queue_with_connector

    r = repo(tmp_path)
    c = FakeConnector(connector_id=DRIVE_CONNECTOR_ID, objects=[
        FakeObject("old", "old.txt", b"previous indexed text"),
        FakeObject("pdf", "ready.pdf", pdf_bytes("PDF batch test content"), "application/pdf"),
        FakeObject("img", "ready.png", png_bytes(), "image/png"),
    ])
    policy = IngestionPolicy(
        item_overrides={
            f"{DRIVE_CONNECTOR_ID}:old": PolicyRule("old full", ProcessingLevel.FULL_INDEX, PrivacyLevel.LOCAL_ONLY),
            f"{DRIVE_CONNECTOR_ID}:pdf": PolicyRule("pdf metadata", ProcessingLevel.METADATA_ONLY, PrivacyLevel.LOCAL_ONLY),
            f"{DRIVE_CONNECTOR_ID}:img": PolicyRule("image metadata", ProcessingLevel.METADATA_ONLY, PrivacyLevel.LOCAL_ONLY),
        }
    )
    ConnectorSyncService(r, tmp_path / "cache", policy).sync(c)
    from app.parsers.service import ParseWorker
    from app.chunking import ChunkingService
    from app.embeddings import EmbeddingService
    ParseWorker(r, ParserRegistry()).run(10)
    ChunkingService(r).run()
    EmbeddingService(r, HashEmbeddingProvider()).run()
    with r.connect() as db:
        previous_chunks = db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        ids=[r["source_item_id"] for r in db.execute("SELECT source_item_id FROM source_items WHERE external_id IN ('pdf','img') ORDER BY external_id").fetchall()]
    report = _process_queue_with_connector(
        r,
        c,
        ids,
        HashEmbeddingProvider(),
        parser_registry_factory=lambda is_image: ParserRegistry(image_ocr=is_image, ocr=StubOCR()),
    )
    assert report["processed"] == 2
    assert report["fully_indexed"] == 2
    assert report["needs_review"] == 0
    assert report["incomplete"] == 0
    assert report["failed"] == 0
    assert report["new_chunks"] == 2
    assert report["new_embeddings"] == 2
    assert {item["filename"] for item in report["items"]} == {"ready.pdf", "ready.png"}
    with r.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == previous_chunks + 2
        assert db.execute("SELECT COUNT(*) FROM source_items WHERE external_id IN ('pdf','img') AND progressive_state='FULLY_INDEXED'").fetchone()[0] == 2


def test_result_category_full_index_discovered_is_incomplete():
    from app.ui.google_drive_ui import _result_category

    category, reason = _result_category("FULL_INDEX", {"state": "DISCOVERED", "parse_job": "PARSED", "sections": 0, "chunks": 0, "embeddings": 0}, {"promoted": True})
    assert category == "INCOMPLETE"
    assert "Requested FULL_INDEX" in reason


def test_result_category_low_confidence_is_needs_review():
    from app.ui.google_drive_ui import _result_category

    category, reason = _result_category("FULL_INDEX", {"state": "LOW_CONFIDENCE"}, {"promoted": True})
    assert category == "NEEDS_REVIEW"
    assert "quality gate" in reason


def test_result_category_fully_indexed_is_success():
    from app.ui.google_drive_ui import _result_category

    category, reason = _result_category("FULL_INDEX", {"state": "FULLY_INDEXED"}, {"promoted": True})
    assert category == "FULLY_INDEXED"
    assert reason == ""


def test_progressive_state_formalizes_real_review_states():
    from app.ingestion.policy import ProgressiveState

    assert ProgressiveState.LOW_CONFIDENCE.value == "LOW_CONFIDENCE"
    assert ProgressiveState.PASSWORD_REQUIRED.value == "PASSWORD_REQUIRED"


def test_stale_parsed_job_is_reprocessed_before_completion(tmp_path):
    r = repo(tmp_path)
    c = FakeConnector(objects=[FakeObject("img", "slide.png", png_bytes(), "image/png")])
    ConnectorSyncService(r, tmp_path / "cache").sync(c)
    provider = HashEmbeddingProvider()
    with r.connect() as db:
        source_item_id = db.execute("SELECT source_item_id FROM source_items").fetchone()[0]
    first = PromotionService(r, tmp_path / "cache").promote_source_item(c, source_item_id, "FULL_INDEX", ParserRegistry(image_ocr=True, ocr=StubOCR()), provider, image_ocr_enabled=True)
    with r.connect() as db:
        did = first["document_id"]
        db.execute("DELETE FROM embeddings WHERE chunk_id IN (SELECT chunk_id FROM chunks WHERE document_id=?)",(did,))
        db.execute("DELETE FROM chunks WHERE document_id=?",(did,))
        db.execute("DELETE FROM document_sections WHERE document_id=?",(did,))
        db.execute("DELETE FROM parsed_documents WHERE document_id=?",(did,))
        db.execute("UPDATE source_items SET progressive_state='DISCOVERED' WHERE source_item_id=?",(source_item_id,))
        db.execute("UPDATE document_sources SET progressive_state='DISCOVERED' WHERE source_item_id=?",(source_item_id,))
        db.execute("UPDATE documents SET progressive_state='DISCOVERED' WHERE document_id=?",(did,))
    second = PromotionService(r, tmp_path / "cache").promote_source_item(c, source_item_id, "FULL_INDEX", ParserRegistry(image_ocr=True, ocr=StubOCR()), provider, image_ocr_enabled=True)
    assert second["parsed"] == 1
    assert second["chunks"] == 1
    assert second["embedded"] == 1


def test_shared_processing_queue_shows_local_and_drive_items(tmp_path):
    from app.ui.processing_queue import DRIVE_CONNECTOR_ID, processing_queue_rows

    root = tmp_path / "local"
    root.mkdir()
    (root / "local.md").write_text("local queue text", encoding="utf-8")
    r = repo(tmp_path)
    FolderScanner(r).scan(root)
    class FakeDrive(FakeConnector):
        connector_type = "google_drive"

    c = FakeDrive(connector_id=DRIVE_CONNECTOR_ID, objects=[FakeObject("drive", "drive.txt", b"drive queue text")])
    ConnectorSyncService(r, tmp_path / "cache", IngestionPolicy(processing_level=ProcessingLevel.FULL_INDEX)).sync(c)

    rows = processing_queue_rows(r, "All")
    assert {row["source"] for row in rows} == {"Local", "Google Drive"}
    assert {row["filename"] for row in processing_queue_rows(r, "Local")} == {"local.md"}
    assert {row["filename"] for row in processing_queue_rows(r, "Google Drive")} == {"drive.txt"}


def test_shared_queue_processes_local_md_pdf_csv_and_image(tmp_path):
    from app.ui.processing_queue import process_queue_items, processing_queue_rows

    root = tmp_path / "local"
    root.mkdir()
    (root / "notes.md").write_text("# Notes\n\nDebug OTP Leakage Outside Production", encoding="utf-8")
    (root / "paper.pdf").write_bytes(pdf_bytes("Local PDF progressive indexing content"))
    (root / "table.csv").write_text("name,value\nalpha,42\nbeta,84\n", encoding="utf-8")
    (root / "slide.png").write_bytes(png_bytes())
    r = repo(tmp_path)
    FolderScanner(r).scan(root)

    ids = [row["queue_id"] for row in processing_queue_rows(r, "Local")]
    report = process_queue_items(
        r,
        ids,
        HashEmbeddingProvider(),
        parser_registry_factory=lambda is_image: ParserRegistry(image_ocr=is_image, ocr=StubOCR()),
    )
    assert report["processed"] == 4
    assert report["fully_indexed"] == 4
    assert report["needs_review"] == 0
    assert report["failed"] == 0
    with r.connect() as db:
        states = {row["filename"]: row["progressive_state"] for row in db.execute("SELECT filename,progressive_state FROM document_sources")}
        section_counts = {row["filename"]: row["sections"] for row in db.execute("""SELECT ds.filename,COUNT(s.section_id) sections
            FROM document_sources ds LEFT JOIN document_sections s ON s.document_id=ds.document_id GROUP BY ds.filename""")}
        chunk_count = db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        embedding_count = db.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0]
    assert states == {"notes.md": "FULLY_INDEXED", "paper.pdf": "FULLY_INDEXED", "slide.png": "FULLY_INDEXED", "table.csv": "FULLY_INDEXED"}
    assert section_counts["table.csv"] == 1
    assert chunk_count == embedding_count
    assert chunk_count >= 4


def test_shared_queue_low_confidence_local_image_needs_review(tmp_path):
    from app.ui.processing_queue import process_queue_items, processing_queue_rows

    root = tmp_path / "local"
    root.mkdir()
    (root / "bad.png").write_bytes(png_bytes())
    r = repo(tmp_path)
    FolderScanner(r).scan(root)
    ids = [row["queue_id"] for row in processing_queue_rows(r, "Local")]
    report = process_queue_items(
        r,
        ids,
        HashEmbeddingProvider(),
        parser_registry_factory=lambda is_image: ParserRegistry(image_ocr=is_image, ocr=StubOCR("6", 0.96)),
    )
    assert report["needs_review"] == 1
    assert report["fully_indexed"] == 0
    assert report["new_chunks"] == 0
    with r.connect() as db:
        row = db.execute("SELECT progressive_state FROM document_sources").fetchone()
    assert row["progressive_state"] in ("LOW_CONFIDENCE", "NEEDS_REVIEW")


def test_shared_queue_repairs_stale_local_parse_job(tmp_path):
    from app.ui.processing_queue import process_queue_items, processing_queue_rows

    root = tmp_path / "local"
    root.mkdir()
    (root / "stale.md").write_text("stale local repair content", encoding="utf-8")
    r = repo(tmp_path)
    FolderScanner(r).scan(root)
    with r.connect() as db:
        source_id = db.execute("SELECT source_id FROM document_sources").fetchone()[0]
        db.execute("UPDATE processing_jobs SET status='PARSED' WHERE source_id=?", (source_id,))

    report = process_queue_items(r, [f"local:{source_id}"], HashEmbeddingProvider())
    assert report["fully_indexed"] == 1
    with r.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM parsed_documents").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0] == 1


def test_shared_queue_local_missing_source_is_incomplete(tmp_path):
    from app.ui.processing_queue import process_queue_items, processing_queue_rows

    root = tmp_path / "local"
    root.mkdir()
    path = root / "missing.md"
    path.write_text("gone", encoding="utf-8")
    r = repo(tmp_path)
    FolderScanner(r).scan(root)
    ids = [row["queue_id"] for row in processing_queue_rows(r, "Local")]
    path.unlink()

    report = process_queue_items(r, ids, HashEmbeddingProvider())
    assert report["incomplete"] == 1
    assert report["failed"] == 0
    assert "missing" in report["items"][0]["reason"]


def test_shared_queue_local_drive_duplicate_reuses_canonical_index(tmp_path):
    from app.ui.processing_queue import DRIVE_CONNECTOR_ID, process_queue_items, processing_queue_rows

    data = b"duplicate local drive text"
    root = tmp_path / "local"
    root.mkdir()
    (root / "same.txt").write_bytes(data)
    r = repo(tmp_path)
    FolderScanner(r).scan(root)
    local_id = [row["queue_id"] for row in processing_queue_rows(r, "Local")][0]
    first = process_queue_items(r, [local_id], HashEmbeddingProvider())
    class FakeDrive(FakeConnector):
        connector_type = "google_drive"

    c = FakeDrive(connector_id=DRIVE_CONNECTOR_ID, objects=[FakeObject("same", "same-drive.txt", data)])
    ConnectorSyncService(r, tmp_path / "cache", IngestionPolicy(processing_level=ProcessingLevel.FULL_INDEX)).sync(c)
    drive_id = [row["queue_id"] for row in processing_queue_rows(r, "Google Drive")][0]
    second = process_queue_items(r, [drive_id], HashEmbeddingProvider(), {DRIVE_CONNECTOR_ID: c})
    with r.connect() as db:
        doc_count = db.execute("SELECT COUNT(DISTINCT document_id) FROM document_sources WHERE availability_status='AVAILABLE'").fetchone()[0]
    assert first["new_embeddings"] == 1
    assert second["new_embeddings"] == 0
    assert second["items"][0]["result category"] == "ALREADY_SEARCHABLE"
    assert doc_count == 1
