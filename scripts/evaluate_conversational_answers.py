from __future__ import annotations

import argparse
import json
import statistics
import tempfile
from pathlib import Path

import fitz
from docx import Document

from app.answering import GroundedTurn, LocalArchiveAnswerService, grounded_turn_from_answer
from app.chunking import ChunkingService
from app.connectors.fake import FakeConnector, FakeObject
from app.database import KnowledgeRepository, MetadataRepository
from app.embeddings import EmbeddingService, HashEmbeddingProvider, SentenceTransformerProvider
from app.ingestion import ConnectorSyncService, FolderScanner
from app.parsers.registry import ParserRegistry
from app.parsers.service import ParseWorker
from app.retrieval import HybridRetriever


class FakeGmail(FakeConnector):
    connector_type = "gmail"


def provider(name: str):
    return SentenceTransformerProvider() if name == "sentence-transformer" else HashEmbeddingProvider()


def build_fixture(root: Path, repository: MetadataRepository, embedding_provider) -> None:
    archive = root / "archive"
    archive.mkdir()
    syllabus = Document()
    syllabus.add_heading("Course Workload Expectations", 1)
    syllabus.add_paragraph("Students are expected to spend minimum 12 hours/week including meetings with clients and advisors on their designated project.")
    syllabus.save(archive / "syllabus.docx")
    pdf = fitz.open()
    page = pdf.new_page()
    page.insert_textbox(
        (72, 72, 520, 220),
        "The results show that the CNN model has the highest accuracy overall at 99.1%. SVM achieved 98.8% accuracy. RF achieved 87.8% accuracy. LR achieved 94.8% accuracy.",
    )
    pdf.save(archive / "scientific_models.pdf")
    pdf.close()
    (archive / "leads.csv").write_text("Entity,Lead Score,Priority,Owner,Status\nAZDPS,90,Very High,Riley,Active\nOther,20,Low,Alex,Paused\n", encoding="utf-8")
    (archive / "pwc.md").write_text("The PwC project faculty advisors are Jordan Lee and Priya Shah.", encoding="utf-8")
    FolderScanner(repository).scan(archive)
    ParseWorker(repository, ParserRegistry()).run(1000)
    ChunkingService(repository).run()
    EmbeddingService(repository, embedding_provider).run()
    gmail = FakeGmail("gmail:eval", [
        FakeObject("m1", "Zerodha weekly account statement.html", b"<p>From: Zerodha</p><p>Your Zerodha weekly account statement is ready.</p><p>Date sent: April 5, 2026.</p><p>Attachment: statement.pdf.</p>", "text/html"),
        FakeObject("a1", "offer_attachment.txt", b"The offer attachment names Jordan Lee as the recruiter. Response is due May 1, 2026. Salary: 85000. Role: Data Analyst.", "text/plain", parent_external_id="m1"),
    ])
    ConnectorSyncService(repository, root / "cache").sync(gmail)
    with repository.connect() as db:
        ids = [row["source_item_id"] for row in db.execute("SELECT source_item_id FROM source_items").fetchall()]
    from app.ui.processing_queue import process_queue_items

    process_queue_items(repository, [f"gmail:{source_item_id}" for source_item_id in ids], embedding_provider, {"gmail:eval": gmail})


def contains_all(text: str, values: list[str]) -> bool:
    normalized = " ".join((text or "").lower().replace(",", "").split())
    return all(str(value).lower().replace(",", "") in normalized for value in values)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--eval", default="evaluation/conversational_qa_eval.json")
    parser.add_argument("--results", default="evaluation/results/conversational_qa_eval.json")
    parser.add_argument("--provider", choices=["hash", "sentence-transformer"], default="hash")
    args = parser.parse_args()
    cases = json.loads(Path(args.eval).read_text(encoding="utf-8"))
    embedding_provider = provider(args.provider)
    records = []
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        repository = MetadataRepository(root / "state.db")
        KnowledgeRepository(repository).initialize()
        build_fixture(root, repository, embedding_provider)
        service = LocalArchiveAnswerService(repository, HybridRetriever(repository, embedding_provider), top_k=8)
        for conversation in cases:
            grounded: list[GroundedTurn] = []
            previous_document = ""
            for index, turn in enumerate(conversation["turns"], start=1):
                answer = service.answer(turn["question"], grounded)
                source_document = answer.primary.result.document_id if answer.primary else ""
                grounded_turn = grounded_turn_from_answer(answer, len(grounded) + 1)
                if grounded_turn:
                    grounded.append(grounded_turn)
                record = {
                    "conversation": conversation["name"],
                    "turn": index,
                    "question": turn["question"],
                    "answer": answer.answer,
                    "expected": turn.get("expected", []),
                    "expected_no_answer": bool(turn.get("no_answer")),
                    "expected_follow_up": bool(turn.get("follow_up")),
                    "actual_follow_up": answer.is_follow_up,
                    "resolved_query": answer.resolved_query,
                    "resolved_query_hit": contains_all(answer.resolved_query, turn.get("resolved_contains", [])) if turn.get("resolved_contains") else True,
                    "answer_hit": answer.status == "NOT_ENOUGH_EVIDENCE" if turn.get("no_answer") else contains_all(answer.answer, turn.get("expected", [])),
                    "source_continuity": (not turn.get("same_source")) or bool(previous_document and source_document == previous_document),
                    "false_context_carryover": any(value.lower() in (answer.resolved_query or "").lower() for value in turn.get("false_carryover_check", [])),
                    "clarification_hit": (not turn.get("clarification")) or answer.retrieval_performed is False,
                    "no_answer_hit": (not turn.get("no_answer")) or answer.status == "NOT_ENOUGH_EVIDENCE",
                    "retrieval_performed": answer.retrieval_performed,
                    "latency_seconds": answer.latency_seconds,
                }
                records.append(record)
                if source_document:
                    previous_document = source_document
    followups = [r for r in records if r["expected_follow_up"]]
    ambiguity_records = [r for r in records if "other one" in r["question"].lower()]
    no_answer_records = [r for r in records if r.get("expected_no_answer")]
    summary = {
        "total_turns": len(records),
        "total_follow_up_turns": len(followups),
        "follow_up_detection_accuracy": sum(1 for r in records if r["expected_follow_up"] == r["actual_follow_up"]) / max(1, len(records)),
        "resolved_query_correctness": sum(1 for r in followups if r["resolved_query_hit"]) / max(1, len(followups)),
        "answer_evidence_hit": sum(1 for r in records if r["answer_hit"]) / max(1, len(records)),
        "source_continuity": sum(1 for r in followups if r["source_continuity"]) / max(1, len(followups)),
        "false_context_carryover_rate": sum(1 for r in records if r["false_context_carryover"]) / max(1, len(records)),
        "ambiguity_accuracy": sum(1 for r in ambiguity_records if r["clarification_hit"]) / max(1, len(ambiguity_records)),
        "no_answer_accuracy": sum(1 for r in no_answer_records if r["no_answer_hit"]) / max(1, len(no_answer_records)),
        "average_latency": statistics.mean(r["latency_seconds"] for r in records) if records else 0.0,
    }
    output = {"summary": summary, "records": records}
    path = Path(args.results)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(output, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
