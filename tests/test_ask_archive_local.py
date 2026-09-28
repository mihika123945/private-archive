from __future__ import annotations

from pathlib import Path

import fitz

from app.answering import LocalArchiveAnswerService, GroundedTurn, grounded_turn_from_answer, resolve_follow_up
from app.database import KnowledgeRepository, MetadataRepository
from app.embeddings import EmbeddingService, HashEmbeddingProvider
from app.ingestion import ConnectorSyncService, FolderScanner
from app.connectors.fake import FakeConnector, FakeObject
from app.parsers.registry import ParserRegistry
from app.parsers.service import ParseWorker
from app.chunking import ChunkingService
from app.retrieval import HybridRetriever, SearchResult
from app.answering.local import candidate_spans, evidence_display_text, score_span
from app.parsers.pdf_parser import PDFParser


def repo(tmp_path: Path) -> MetadataRepository:
    r = MetadataRepository(tmp_path / "state.db")
    KnowledgeRepository(r).initialize()
    return r


def index_local(root: Path, r: MetadataRepository):
    FolderScanner(r).scan(root)
    ParseWorker(r, ParserRegistry()).run(1000)
    ChunkingService(r).run()
    provider = HashEmbeddingProvider()
    EmbeddingService(r, provider).run()
    return provider


def answer_service(r: MetadataRepository, provider) -> LocalArchiveAnswerService:
    return LocalArchiveAnswerService(r, HybridRetriever(r, provider), top_k=6)


def ask_with_context(service: LocalArchiveAnswerService, question: str, turns: list[GroundedTurn]):
    answer = service.answer(question, turns)
    grounded = grounded_turn_from_answer(answer, len(turns) + 1)
    if grounded:
        turns.append(grounded)
    return answer


class RankedRetriever:
    def __init__(self, results):
        self.results = results

    def search(self, query: str, limit: int):
        return self.results[:limit]

    def expand_context(self, results):
        return results


def test_ask_archive_numeric_docx_workload_answer(tmp_path):
    from docx import Document

    root = tmp_path / "archive"
    root.mkdir()
    path = root / "BNAD 597A-001_Syllabus_Spring26.docx"
    doc = Document()
    doc.add_heading("Course Workload Expectations", 1)
    doc.add_paragraph("Students are expected to spend minimum 12 hours/week including meetings with clients and advisors on their designated project.")
    doc.save(path)
    provider = index_local(root, repo(tmp_path))
    r = MetadataRepository(tmp_path / "state.db")

    answer = answer_service(r, provider).answer("How many hours per week are students expected to spend on the project?")

    assert answer.status == "ANSWER_FOUND"
    assert "12 hours/week" in answer.answer
    assert answer.primary
    assert answer.primary.result.filename == "BNAD 597A-001_Syllabus_Spring26.docx"
    assert "Course Workload Expectations" in answer.primary.result.text


def test_ask_archive_percentage_date_and_person_spans(tmp_path):
    root = tmp_path / "archive"
    root.mkdir()
    (root / "course.md").write_text(
        "Final presentation is worth 25% of the grade.\n\nThe kickoff meeting is scheduled for March 12, 2026.\n\nJordan Lee is responsible for the data pipeline.",
        encoding="utf-8",
    )
    r = repo(tmp_path)
    provider = index_local(root, r)
    service = answer_service(r, provider)

    assert "25%" in service.answer("What percentage is the final presentation worth?").answer
    assert "March 12, 2026" in service.answer("When is the kickoff meeting scheduled?").answer
    assert "Jordan Lee" in service.answer("Who is responsible for the data pipeline?").answer


def test_ask_archive_pdf_fact_answer(tmp_path):
    root = tmp_path / "archive"
    root.mkdir()
    path = root / "policy.pdf"
    pdf = fitz.open()
    page = pdf.new_page()
    page.insert_text((72, 72), "Expense reports must be submitted within 14 days of travel.")
    pdf.save(path)
    pdf.close()
    r = repo(tmp_path)
    provider = index_local(root, r)

    answer = answer_service(r, provider).answer("How many days are allowed to submit expense reports?")

    assert answer.status == "ANSWER_FOUND"
    assert "14 days" in answer.answer
    assert answer.primary and answer.primary.result.filename == "policy.pdf"


def test_pdf_cleanup_repairs_scientific_line_wraps_without_removing_real_hyphens():
    raw = (
        "Figure 2 shows an implemented design\n"
        "that is battery operated and small. Briefly, the design lever-\n"
        "ages recent advances in very bright UV LEDs (~50 - 100\n"
        "mW) and high-resolution spectrome-\n"
        "ters. The design uses 12 LEDs that\n"
        "span the UV-A,B and C ranges. The field-portable device uses deep-learning analysis."
    )

    cleaned = PDFParser._clean_pdf_text(raw)

    assert "design leverages recent advances" in cleaned
    assert "spectrometers" in cleaned
    assert "The design uses 12 LEDs that span" in cleaned
    assert "field-portable" in cleaned
    assert "deep-learning" in cleaned


def test_how_many_quantity_prefers_count_over_power_fragment():
    question = "How many LEDs does the portable device use?"
    result = SearchResult("c", "d", "", "paper.pdf", "paper.pdf", 0.03, page_number=3)
    power = "ages recent advances in very bright UV LEDs (~50 - 100 mW)"
    count = "The design uses 12 LEDs that span the UV-A,B and C ranges."

    assert score_span(question, count, result) > score_span(question, power, result)
    assert power not in candidate_spans(power)


def test_section_title_detection_rejects_wrapped_body_fragments(tmp_path):
    result = SearchResult(
        "c",
        "d",
        "that is battery operated and small. Briefly, the design lever-\n\nThe design uses 12 LEDs that span the UV-A,B and C ranges.",
        "paper.pdf",
        "paper.pdf",
        0.5,
        page_number=3,
    )
    service = LocalArchiveAnswerService(repo(tmp_path), object())

    block = service._evidence_block(result, "The design uses 12 LEDs that span the UV-A,B and C ranges.")

    assert block.section == ""


def test_ask_archive_structured_row_answer(tmp_path):
    root = tmp_path / "archive"
    root.mkdir()
    (root / "az_entity_leads_1.csv").write_text("Entity,Lead Score\nAZDPS,90\nOther,20\n", encoding="utf-8")
    r = repo(tmp_path)
    provider = index_local(root, r)

    answer = answer_service(r, provider).answer("What is the lead score for AZDPS?")

    assert answer.status == "ANSWER_FOUND"
    assert "AZDPS" in answer.answer
    assert "90" in answer.answer
    assert answer.primary and answer.primary.result.sheet_name == "az_entity_leads_1"


class FakeGmail(FakeConnector):
    connector_type = "gmail"


def test_ask_archive_email_body_and_attachment_evidence(tmp_path):
    r = repo(tmp_path)
    connector = FakeGmail("gmail:user", [
        FakeObject("m1", "Interview Update.html", b"<p>Interview is scheduled for April 3, 2026.</p>", "text/html"),
        FakeObject("a1", "offer.txt", b"The offer letter names Jordan Lee as the recruiter.", "text/plain"),
    ])
    ConnectorSyncService(r, tmp_path / "cache").sync(connector)
    with r.connect() as db:
        ids = [row["source_item_id"] for row in db.execute("SELECT source_item_id FROM source_items").fetchall()]
    from app.ui.processing_queue import process_queue_items

    provider = HashEmbeddingProvider()
    process_queue_items(r, [f"gmail:{source_item_id}" for source_item_id in ids], provider, {"gmail:user": connector})
    service = answer_service(r, provider)

    assert "April 3, 2026" in service.answer("When is the interview scheduled?").answer
    assert "Jordan Lee" in service.answer("Who is named as the recruiter?").answer


def test_ask_archive_no_answer_and_duplicate_suppression(tmp_path):
    root = tmp_path / "archive"
    root.mkdir()
    (root / "one.md").write_text("Alpha budget is 42 dollars.", encoding="utf-8")
    (root / "two.md").write_text("Alpha budget is 42 dollars.", encoding="utf-8")
    r = repo(tmp_path)
    provider = index_local(root, r)
    service = answer_service(r, provider)

    no_answer = service.answer("What is the zxqv-not-present sentinel?")
    assert no_answer.status == "NOT_ENOUGH_EVIDENCE"
    answer = service.answer("What is the alpha budget?")
    keys = {(block.result.document_id, block.result.text[:120]) for block in answer.supporting}
    assert len(keys) == len(answer.supporting)


def test_ask_archive_service_uses_shared_retrieval_and_no_llm_calls(tmp_path):
    class Retriever:
        def __init__(self):
            self.search_called = False
            self.expand_called = False

        def search(self, question, top_k):
            self.search_called = True
            return [SearchResult("c", "d", "The answer is 7 days.", "file.md", "file.md", 1.0)]

        def expand_context(self, results):
            self.expand_called = True
            return results

    r = repo(tmp_path)
    retriever = Retriever()
    answer = LocalArchiveAnswerService(r, retriever).answer("How many days?")

    assert retriever.search_called
    assert retriever.expand_called
    assert answer.status == "ANSWER_FOUND"
    assert "7 days" in answer.answer


def test_followup_syllabus_include_meetings_retrieves_again(tmp_path):
    from docx import Document

    root = tmp_path / "archive"
    root.mkdir()
    path = root / "syllabus.docx"
    doc = Document()
    doc.add_heading("Course Workload Expectations", 1)
    doc.add_paragraph("Students are expected to spend minimum 12 hours/week including meetings with clients and advisors on their designated project.")
    doc.save(path)
    r = repo(tmp_path)
    provider = index_local(root, r)
    service = answer_service(r, provider)
    turns: list[GroundedTurn] = []

    first = ask_with_context(service, "How many hours per week are students expected to spend on the project?", turns)
    follow = ask_with_context(service, "Does that include meetings?", turns)

    assert "12 hours/week" in first.answer
    assert follow.is_follow_up
    assert "meetings with clients and advisors" in follow.answer
    assert follow.retrieval_performed
    assert follow.primary and follow.primary.result.document_id == first.primary.result.document_id


def test_followup_cnn_svm_and_higher_numeric_comparison(tmp_path):
    root = tmp_path / "archive"
    root.mkdir()
    (root / "models.md").write_text(
        "The results show that the CNN model has the highest accuracy overall at 99.1%, followed by SVM at 98.8%, RF at 87.8%, and LR at 94.8%.",
        encoding="utf-8",
    )
    r = repo(tmp_path)
    provider = index_local(root, r)
    service = answer_service(r, provider)
    turns: list[GroundedTurn] = []

    cnn = ask_with_context(service, "What accuracy did the CNN achieve?", turns)
    svm = ask_with_context(service, "What about SVM?", turns)
    higher = ask_with_context(service, "Which one was higher?", turns)

    assert "99.1%" in cnn.answer
    assert svm.is_follow_up
    assert "98.8%" in svm.answer
    assert higher.is_follow_up
    assert "CNN" in higher.answer and "99.1%" in higher.answer


def test_metric_answer_selection_uses_answer_bearing_top_k_not_rank_one_caption(tmp_path):
    caption = (
        "Figure 4. The Accuracy, Precision, Recall, and F1 Scores of the candidate algorithms used to train "
        "potential models for the device: Logistic Regression (LR), Random Forest (RF), Support Vector Machine (SVM), and CNN."
    )
    body = (
        "The results show that the CNN model has the highest accuracy overall at 99.1%, followed by SVM at 98.8%, "
        "RF at 87.8%, and LR at 94.8%."
    )
    results = [
        SearchResult("caption", "doc", caption, "metrics.pdf", "metrics.pdf", 0.036425, 5),
        SearchResult("body", "doc", body, "metrics.pdf", "metrics.pdf", 0.036425, 7),
    ]
    service = LocalArchiveAnswerService(repo(tmp_path), RankedRetriever(results), top_k=2)

    answer = service.answer("What is the accuracy of SVM?")

    assert "98.8%" in answer.answer
    assert "99.1%" not in answer.answer
    assert answer.primary and answer.primary.result.page_number == 7
    assert answer.primary.display_text == body
    assert answer.supporting
    assert "Figure 4" in answer.supporting[0].display_text


def test_metric_entity_value_association_for_multiple_models(tmp_path):
    root = tmp_path / "archive"
    root.mkdir()
    (root / "metrics.md").write_text(
        "Figure 4. The Accuracy, Precision, Recall, and F1 Scores of the candidate algorithms used to train potential models for the device: Logistic Regression (LR), Random Forest (RF), Support Vector Machine (SVM), and CNN.\n\n"
        "The results show that the CNN model has the highest accuracy overall at 99.1%, followed by SVM at 98.8%, RF at 87.8%, and LR at 94.8%.",
        encoding="utf-8",
    )
    r = repo(tmp_path)
    provider = index_local(root, r)
    service = answer_service(r, provider)

    assert service.answer("What accuracy did the CNN achieve?").answer == "CNN at 99.1%"
    assert service.answer("What is the accuracy of SVM?").answer == "SVM at 98.8%"
    assert service.answer("What accuracy did RF achieve?").answer == "RF at 87.8%"
    assert service.answer("What was the accuracy of Logistic Regression?").answer == "LR at 94.8%"
    highest = service.answer("Which model had the highest accuracy?").answer
    assert "CNN" in highest and "99.1%" in highest


def test_supporting_evidence_snippet_is_answer_centered_and_sentence_bounded():
    text = (
        "am and Metonitazene are mentioned in neighboring caption text. "
        "Figure 4 describes Accuracy, Precision, Recall, and F1 Scores for LR, RF, SVM, and CNN. "
        "The results show that the CNN model has the highest accuracy overall at 99.1%, followed by SVM at 98.8%, RF at 87.8%, and LR at 94.8%. "
        "xtract. (F), diazepam appears in a separate caption."
    )
    result = SearchResult("body", "doc", text, "metrics.pdf", "metrics.pdf", 0.03, page_number=7)

    snippet = evidence_display_text(result, "What is the accuracy of SVM?", "SVM at 98.8%")

    assert snippet.startswith("The results show")
    assert "SVM at 98.8%" in snippet
    assert "am and Metonitazene" not in snippet
    assert "xtract. (F)" not in snippet


def test_supporting_evidence_structured_data_keeps_complete_matching_row():
    text = (
        "Entity | Lead Score | Priority\n"
        "Row 1: Other | 20 | Low\n"
        "Row 2: AZDPS | 90 | Very High\n"
        "Row 3: Another | 40 | Medium"
    )
    result = SearchResult("row", "doc", text, "leads.csv", "leads.csv", 0.5, sheet_name="Leads")

    snippet = evidence_display_text(result, "What is the lead score for AZDPS?", "AZDPS 90")

    assert "Row 2: AZDPS | 90 | Very High" in snippet
    assert "Row 1" not in snippet


def test_supporting_evidence_email_excerpt_uses_relevant_sentence(tmp_path):
    result = SearchResult(
        "email",
        "doc",
        "Hello. Your interview is scheduled for April 3, 2026. Thanks.",
        "Interview Update.html",
        "Interview Update.html",
        0.5,
    )
    service = LocalArchiveAnswerService(repo(tmp_path), object())

    block = service._evidence_block(result, "April 3, 2026", "When is the interview scheduled?")

    assert block.display_text == "Your interview is scheduled for April 3, 2026."


def test_fresh_runtime_preserves_scientific_numeric_answers(tmp_path):
    root = tmp_path / "archive"
    root.mkdir()
    (root / "device.md").write_text(
        "The design uses 12 LEDs that span the UV-A,B and C ranges.\n\n"
        "The approximate cost of the device is ~$2,000.\n\n"
        "A full fingerprint scan takes ~1 minute.",
        encoding="utf-8",
    )
    (root / "syllabus.md").write_text(
        "Students are expected to spend minimum 12 hours/week including meetings with clients and advisors on their designated project.",
        encoding="utf-8",
    )
    r = repo(tmp_path)
    provider = index_local(root, r)
    service = answer_service(r, provider)

    assert "12 LEDs" in service.answer("How many LEDs does the portable device use?").answer
    assert "$2,000" in service.answer("What is the approximate cost of the device?").answer
    assert "~1 minute" in service.answer("How long does a full fingerprint scan take?").answer
    assert "12 hours/week" in service.answer("How many hours per week are students expected to spend on the project?").answer


def test_followup_spreadsheet_row_carries_entity(tmp_path):
    root = tmp_path / "archive"
    root.mkdir()
    (root / "leads.csv").write_text("Entity,Lead Score,Priority\nAZDPS,90,Very High\nOther,20,Low\n", encoding="utf-8")
    r = repo(tmp_path)
    provider = index_local(root, r)
    service = answer_service(r, provider)
    turns: list[GroundedTurn] = []

    first = ask_with_context(service, "What is the lead score for AZDPS?", turns)
    follow = ask_with_context(service, "What priority does it have?", turns)

    assert "90" in first.answer
    assert follow.is_follow_up
    assert "Very High" in follow.answer


def test_followup_email_sent_date_and_attachment_metadata(tmp_path):
    r = repo(tmp_path)
    connector = FakeGmail("gmail:zerodha", [
        FakeObject(
            "m1",
            "Zerodha weekly account statement.html",
            b"<p>Your Zerodha weekly account statement is ready.</p><p>Date sent: April 5, 2026.</p><p>Attachment: statement.pdf.</p>",
            "text/html",
        )
    ])
    ConnectorSyncService(r, tmp_path / "cache").sync(connector)
    with r.connect() as db:
        ids = [row["source_item_id"] for row in db.execute("SELECT source_item_id FROM source_items").fetchall()]
    from app.ui.processing_queue import process_queue_items

    provider = HashEmbeddingProvider()
    process_queue_items(r, [f"gmail:{source_item_id}" for source_item_id in ids], provider, {"gmail:zerodha": connector})
    service = answer_service(r, provider)
    turns: list[GroundedTurn] = []

    first = ask_with_context(service, "What did the Zerodha weekly account statement email say?", turns)
    date = ask_with_context(service, "When was it sent?", turns)
    attachment = ask_with_context(service, "Did it have an attachment?", turns)

    assert "weekly account statement" in first.answer.lower()
    assert date.is_follow_up and "April 5, 2026" in date.answer
    assert attachment.is_follow_up and "statement.pdf" in attachment.answer


def test_followup_topic_reset_does_not_carry_previous_context(tmp_path):
    root = tmp_path / "archive"
    root.mkdir()
    (root / "models.md").write_text("CNN achieved 99.1% accuracy. SVM achieved 98.8% accuracy.", encoding="utf-8")
    (root / "pwc.md").write_text("The PwC project faculty advisors are Jordan Lee and Priya Shah.", encoding="utf-8")
    r = repo(tmp_path)
    provider = index_local(root, r)
    service = answer_service(r, provider)
    turns: list[GroundedTurn] = []

    ask_with_context(service, "What accuracy did CNN achieve?", turns)
    second = ask_with_context(service, "Who are the PwC faculty advisors?", turns)

    assert not second.is_follow_up
    assert "Jordan Lee" in second.answer and "Priya Shah" in second.answer


def test_ambiguous_other_one_asks_for_clarification():
    turn = GroundedTurn(
        1,
        "Compare CNN, SVM and RF.",
        "Compare CNN, SVM and RF.",
        "CNN 99.1%, SVM 98.8%, RF 87.8%",
        document_id="d",
        entities=["CNN", "SVM", "RF"],
        topics=["accuracy"],
    )

    resolved = resolve_follow_up("What about the other one?", [turn])

    assert resolved.needs_clarification
    assert "Please specify" in resolved.clarification
