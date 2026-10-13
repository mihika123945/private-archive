from __future__ import annotations

from pathlib import Path

from app.config import Settings
from app.database import MetadataRepository
from app.demo import (
    DEMO_ENV_VAR,
    DEMO_RUNTIME_ENV_VAR,
    EXAMPLE_QUERIES,
    demo_answer_mode_options,
    demo_status_cards,
    ensure_demo_seed,
    reset_demo_runtime,
)
from app.embeddings import HashEmbeddingProvider
from app.retrieval import HybridRetriever


def _demo_repo(tmp_path: Path, monkeypatch) -> MetadataRepository:
    monkeypatch.setenv(DEMO_ENV_VAR, "1")
    monkeypatch.setenv(DEMO_RUNTIME_ENV_VAR, str(tmp_path / "demo_runtime"))
    monkeypatch.setenv("LOCAL_RAG_DATA_DIR", str(tmp_path / "real_runtime_should_not_be_used"))
    settings = Settings.from_environment()
    settings.ensure_directories()
    repo = MetadataRepository(settings.database_path)
    repo.initialize()
    ensure_demo_seed(repo)
    return repo


def test_demo_runtime_ignores_real_runtime_override(tmp_path, monkeypatch):
    repo = _demo_repo(tmp_path, monkeypatch)
    assert repo.database_path == tmp_path / "demo_runtime" / "data" / "archive.db"
    assert not (tmp_path / "real_runtime_should_not_be_used" / "metadata.db").exists()


def test_demo_seed_creates_synthetic_sources_chunks_and_embeddings(tmp_path, monkeypatch):
    repo = _demo_repo(tmp_path, monkeypatch)
    with repo.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM documents WHERE document_id LIKE 'demo_%'").fetchone()[0] == 7
        assert db.execute("SELECT COUNT(*) FROM document_sources WHERE document_id LIKE 'demo_%'").fetchone()[0] == 8
        assert db.execute("SELECT COUNT(*) FROM chunks WHERE chunk_id LIKE 'demo_%'").fetchone()[0] == 7
        assert db.execute("SELECT COUNT(*) FROM embeddings WHERE model_name='local-hash-embedding'").fetchone()[0] == 7
        assert db.execute("SELECT COUNT(*) FROM chunks_fts WHERE chunk_id LIKE 'demo_%'").fetchone()[0] == 7


def test_demo_retrieval_answers_expected_questions(tmp_path, monkeypatch):
    repo = _demo_repo(tmp_path, monkeypatch)
    retriever = HybridRetriever(repo, HashEmbeddingProvider())
    checks = {
        "What was the total on the March invoice?": "March_Invoice_Email.html",
        "Which recruiter asked for interview availability?": "Interview_Availability_Email.html",
        "What date is the Denver trip?": "Denver_Trip_Confirmation.eml",
        "What did the research report say about retrieval accuracy?": "Retrieval_Research_Report.md",
        "Where else does this document appear?": "Project_Deadline_Memo.md",
        "What is the policy renewal date?": "Policy_Renewal_Notice.txt",
        "Which source contains the project deadline?": "Project_Deadline_Memo.md",
    }
    for question, expected_filename in checks.items():
        results = retriever.search(question, 3)
        assert results, question
        assert any(result.filename == expected_filename for result in results), question


def test_demo_status_cards_cover_all_public_sources():
    labels = {row["Source"] for row in demo_status_cards()}
    assert {"Local Files", "iCloud Drive", "Google Drive", "Gmail", "Outlook", "Dropbox"} <= labels


def test_demo_hides_external_answer_modes():
    assert demo_answer_mode_options() == ["Local answer engine"]


def test_demo_example_queries_are_present():
    assert len(EXAMPLE_QUERIES) == 7
    assert any("March invoice" in item.question for item in EXAMPLE_QUERIES)


def test_demo_reset_deletes_only_demo_runtime(tmp_path, monkeypatch):
    monkeypatch.setenv(DEMO_ENV_VAR, "1")
    monkeypatch.setenv(DEMO_RUNTIME_ENV_VAR, str(tmp_path / "demo_runtime"))
    normal_file = tmp_path / "normal_runtime" / "keep.txt"
    demo_file = tmp_path / "demo_runtime" / "delete.txt"
    normal_file.parent.mkdir()
    demo_file.parent.mkdir()
    normal_file.write_text("keep", encoding="utf-8")
    demo_file.write_text("delete", encoding="utf-8")
    reset_demo_runtime()
    assert normal_file.exists()
    assert not demo_file.exists()


def test_normal_settings_are_preserved_when_demo_mode_off(tmp_path, monkeypatch):
    monkeypatch.delenv(DEMO_ENV_VAR, raising=False)
    monkeypatch.delenv(DEMO_RUNTIME_ENV_VAR, raising=False)
    monkeypatch.setenv("LOCAL_RAG_DATA_DIR", str(tmp_path / "normal_data"))
    settings = Settings.from_environment()
    assert settings.database_path == tmp_path / "normal_data" / "metadata.db"
