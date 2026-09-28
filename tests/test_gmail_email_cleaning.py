from __future__ import annotations

import json

from app.database import MetadataRepository
from app.embeddings import HashEmbeddingProvider
from app.ingestion import ConnectorSyncService
from app.ingestion.policy import IngestionPolicy, ProcessingLevel
from app.parsers.email_body_parser import EmailBodyParser, clean_url, normalize_email_blocks, url_tracking_ratio
from app.parsers.registry import ParserRegistry
from app.retrieval import HybridRetriever


def repo(tmp_path):
    r = MetadataRepository(tmp_path / "state.db")
    r.initialize()
    return r


def noisy_job_html() -> str:
    return """
    <html><head><style>.x{}</style><script>bad()</script></head><body>
      <a href="https://www.linkedin.com/comm/jobs/alerts?midToken=secret&trkEmail=nope&trackingId=123">Manage alerts</a>
      <h2>Business Analyst</h2>
      <p>IndusInd Bank</p>
      <p>Mumbai Metropolitan Region</p>
      <a href="https://www.linkedin.com/comm/jobs/view/4450094585/?trackingId=abc&otpToken=secret&utm_source=email">View job</a>
      <hr>
      <h2>Business Intelligence Engineer II</h2>
      <p>Amazon</p>
      <a href="https://example.com/apply?gclid=abc&utm_campaign=x">Apply</a>
      <p>unsubscribe from this alert</p>
    </body></html>
    """


def multi_job_html() -> str:
    return """
    <html><body>
      <h2>Business Analyst</h2>
      <p>IndusInd Bank</p>
      <p>Mumbai</p>
      <a href="https://www.linkedin.com/comm/jobs/view/1/?trackingId=secret">Apply with resume & profile</a>
      <h2>Business Analyst</h2>
      <p>BNP Paribas</p>
      <p>Mumbai</p>
      <a href="https://www.linkedin.com/comm/jobs/view/2/?otpToken=secret">View job</a>
      <h2>Banking - Business Analytics Analyst - Officer</h2>
      <p>Citi</p>
      <p>Mumbai</p>
      <a href="https://www.linkedin.com/comm/jobs/view/3/?utm_source=email">View job</a>
    </body></html>
    """


def test_clean_url_strips_tracking_and_caps_display():
    cleaned = clean_url("https://www.linkedin.com/comm/jobs/view/4450094585/?trackingId=abc&otpToken=secret&utm_source=email&x=1")
    assert cleaned == "www.linkedin.com/comm/jobs/view/4450094585/?x=1"
    assert "trackingId" not in cleaned
    assert "otpToken" not in cleaned
    assert "utm_" not in cleaned


def test_email_blocks_remove_tracking_boilerplate_and_keep_anchor_text():
    blocks = normalize_email_blocks(noisy_job_html())
    text = "\n".join(blocks)
    assert "Business Analyst" in text
    assert "IndusInd Bank" in text
    assert "View job" in text
    assert "otpToken" not in text
    assert "midToken" not in text
    assert "trkEmail" not in text
    assert "unsubscribe" not in text.lower()
    assert url_tracking_ratio(text) == 0


def test_email_parser_creates_structural_sections_with_subject_relevance(tmp_path):
    path = tmp_path / "connector-cache" / "gmail" / "gmail_test" / "job.html"
    path.parent.mkdir(parents=True)
    path.write_text(noisy_job_html(), encoding="utf-8")
    parser = EmailBodyParser()
    parser.set_source_metadata({"subject": "Business Analyst at IndusInd Bank", "from": "LinkedIn Job Alerts", "date": "Aug 19, 2026", "account": "me@example.com", "matched_categories": ["JOB_CAREER"]})
    parsed = parser.parse(path, "doc")
    assert parsed.parser_name == "gmail_email_body"
    assert len(parsed.sections) >= 2
    assert parsed.sections[0].confidence >= parsed.sections[-1].confidence
    assert "Subject: Business Analyst at IndusInd Bank" in parsed.sections[0].text
    assert not parsed.sections[0].text.startswith("Subject:")
    assert "otpToken" not in "\n".join(section.text for section in parsed.sections)


def test_email_parser_extracts_job_card_section_metadata(tmp_path):
    path = tmp_path / "connector-cache" / "gmail" / "gmail_test" / "jobs.html"
    path.parent.mkdir(parents=True)
    path.write_text(multi_job_html(), encoding="utf-8")
    parser = EmailBodyParser()
    parser.set_source_metadata({"subject": "Business Analyst at IndusInd Bank", "from": "LinkedIn Job Alerts", "matched_categories": ["JOB_CAREER"]})
    parsed = parser.parse(path, "doc")
    cards = [json.loads(section.structured_data or "{}") for section in parsed.sections if section.section_type == "JOB_CARD"]

    assert [card["section_title"] for card in cards] == [
        "Business Analyst \u2014 IndusInd Bank",
        "Business Analyst \u2014 BNP Paribas",
        "Banking - Business Analytics Analyst - Officer \u2014 Citi",
    ]
    assert cards[0]["job_title"] == "Business Analyst"
    assert cards[0]["company"] == "IndusInd Bank"
    assert cards[0]["location"] == "Mumbai"
    assert cards[0]["parent_email_subject"] == "Business Analyst at IndusInd Bank"
    assert "trackingId" not in cards[0]["job_url"]


def test_registry_uses_email_parser_only_for_gmail_cache(tmp_path):
    gmail_path = tmp_path / "connector-cache" / "gmail" / "gmail_test" / "a.html"
    local_path = tmp_path / "a.html"
    assert ParserRegistry().get(gmail_path).name == "gmail_email_body"
    assert ParserRegistry().get(local_path).name == "text"


def test_gmail_retrieval_prefers_matching_section_without_tracking_noise(tmp_path):
    from app.connectors.fake import FakeConnector, FakeObject
    from app.chunking import ChunkingService
    from app.embeddings import EmbeddingService
    from app.parsers.service import ParseWorker

    r = repo(tmp_path)
    connector_id = "gmail:test"
    item = FakeObject("job", "Business Analyst at IndusInd Bank.html", noisy_job_html().encode("utf-8"), "text/html")
    c = FakeConnector(connector_id=connector_id, objects=[item])
    c.connector_type = "gmail"
    ConnectorSyncService(r, tmp_path / "connector-cache", IngestionPolicy(processing_level=ProcessingLevel.FULL_INDEX)).sync(c)
    with r.connect() as db:
        db.execute("""UPDATE source_items SET metadata_json=? WHERE connector_id=?""", ('{"subject":"Business Analyst at IndusInd Bank","from":"LinkedIn Job Alerts","matched_categories":["JOB_CAREER"]}', connector_id))
        db.execute("""UPDATE document_sources SET metadata_json=? WHERE connector_type='gmail'""", ('{"subject":"Business Analyst at IndusInd Bank","from":"LinkedIn Job Alerts","matched_categories":["JOB_CAREER"]}',))
    ParseWorker(r, ParserRegistry()).run(10)
    ChunkingService(r, max_chars=800, overlap=0).run()
    EmbeddingService(r, HashEmbeddingProvider()).run()
    results = HybridRetriever(r, HashEmbeddingProvider()).search("Business Analyst IndusInd Bank", 5)
    assert results
    assert "IndusInd Bank" in results[0].text
    assert "otpToken" not in results[0].text
    assert "midToken" not in results[0].text
    amazon = HybridRetriever(r, HashEmbeddingProvider()).search("Amazon Business Intelligence Engineer", 5)
    assert amazon and "Amazon" in amazon[0].text


def test_gmail_retrieval_carries_section_title_metadata(tmp_path):
    from app.connectors.fake import FakeConnector, FakeObject
    from app.chunking import ChunkingService
    from app.embeddings import EmbeddingService
    from app.parsers.service import ParseWorker

    r = repo(tmp_path)
    connector_id = "gmail:test"
    item = FakeObject("job", "Business Analyst at IndusInd Bank.html", multi_job_html().encode("utf-8"), "text/html")
    c = FakeConnector(connector_id=connector_id, objects=[item])
    c.connector_type = "gmail"
    ConnectorSyncService(r, tmp_path / "connector-cache", IngestionPolicy(processing_level=ProcessingLevel.FULL_INDEX)).sync(c)
    with r.connect() as db:
        metadata = '{"subject":"Business Analyst at IndusInd Bank","from":"LinkedIn Job Alerts","matched_categories":["JOB_CAREER"]}'
        db.execute("UPDATE source_items SET metadata_json=? WHERE connector_id=?", (metadata, connector_id))
        db.execute("UPDATE document_sources SET metadata_json=? WHERE connector_type='gmail'", (metadata,))
    ParseWorker(r, ParserRegistry()).run(10)
    ChunkingService(r, max_chars=500, overlap=0).run()
    EmbeddingService(r, HashEmbeddingProvider()).run()

    results = HybridRetriever(r, HashEmbeddingProvider()).search("Business Analyst BNP Paribas", 5)
    metadata = json.loads(results[0].structured_data or "{}")

    assert metadata["section_title"] == "Business Analyst \u2014 BNP Paribas"
    assert metadata["company"] == "BNP Paribas"
    assert metadata["parent_email_subject"] == "Business Analyst at IndusInd Bank"
