from __future__ import annotations

import argparse
import json
import statistics
from pathlib import Path

from app.answering import LocalArchiveAnswerService
from app.database import MetadataRepository
from app.embeddings import HashEmbeddingProvider, SentenceTransformerProvider
from app.retrieval import HybridRetriever


def provider(name: str):
    return SentenceTransformerProvider() if name == "sentence-transformer" else HashEmbeddingProvider()


def contains(text: str, phrase: str | None) -> bool:
    if not phrase:
        return False
    return " ".join(phrase.lower().split()) in " ".join((text or "").lower().split())


def malformed(text: str) -> bool:
    stripped = " ".join((text or "").split())
    return bool(stripped) and (
        stripped[:1].islower()
        or stripped.startswith(("ages ", "ters ", "tion ", "cial "))
        or stripped.endswith("-")
    )


def numeric_hit(text: str, expected_values: list[str]) -> bool:
    normalized = " ".join((text or "").lower().replace(",", "").split())
    return all(str(value).lower().replace(",", "") in normalized for value in expected_values)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default="data/metadata.db")
    parser.add_argument("--eval", default="evaluation/retrieval_hardening_eval.json")
    parser.add_argument("--results", default="evaluation/results/local_answer_eval.json")
    parser.add_argument("--provider", choices=["hash", "sentence-transformer"], default="sentence-transformer")
    args = parser.parse_args()
    cases = json.loads(Path(args.eval).read_text(encoding="utf-8"))
    repo = MetadataRepository(Path(args.db))
    repo.initialize()
    embedding_provider = provider(args.provider)
    service = LocalArchiveAnswerService(repo, HybridRetriever(repo, embedding_provider))
    records = []
    for case in cases:
        answer = service.answer(case["question"])
        expected_phrase = case.get("expected_answer_bearing_text")
        expected_values = case.get("expected_numeric_values") or []
        answerable = bool(case.get("answerable"))
        source = answer.primary.result.filename if answer.primary else ""
        evidence = answer.primary.result.text if answer.primary else ""
        page = answer.primary.result.page_number if answer.primary else None
        records.append({
            "question": case["question"],
            "answerable": answerable,
            "expected_document": case.get("expected_document"),
            "expected_page": case.get("expected_page"),
            "expected_phrase": expected_phrase,
            "expected_numeric_values": expected_values,
            "status": answer.status,
            "answer": answer.answer,
            "source": source,
            "page": page,
            "answer_substring_hit": contains(answer.answer, expected_phrase) if answerable else answer.status == "NOT_ENOUGH_EVIDENCE",
            "numeric_answer_hit": numeric_hit(answer.answer, expected_values) if expected_values else None,
            "malformed_answer": malformed(answer.answer),
            "source_hit": source == case.get("expected_document") if answerable else answer.status == "NOT_ENOUGH_EVIDENCE",
            "page_hit": page == case.get("expected_page") if case.get("expected_page") else None,
            "evidence_hit": contains(evidence, expected_phrase) if answerable else answer.status == "NOT_ENOUGH_EVIDENCE",
            "latency_seconds": answer.latency_seconds,
        })
    total = len(records)
    answerable_records = [record for record in records if record["answerable"]]
    no_answer_records = [record for record in records if not record["answerable"]]
    numeric_records = [record for record in records if record["numeric_answer_hit"] is not None]
    page_records = [record for record in records if record["page_hit"] is not None]
    summary = {
        "total_questions": total,
        "answer_substring_hit@1": sum(1 for r in answerable_records if r["answer_substring_hit"]) / max(1, len(answerable_records)),
        "numeric_answer_accuracy": sum(1 for r in numeric_records if r["numeric_answer_hit"]) / max(1, len(numeric_records)),
        "malformed_answer_rate": sum(1 for r in records if r["malformed_answer"]) / max(1, len(records)),
        "source_hit@1": sum(1 for r in answerable_records if r["source_hit"]) / max(1, len(answerable_records)),
        "page_accuracy": sum(1 for r in page_records if r["page_hit"]) / max(1, len(page_records)),
        "evidence_hit@1": sum(1 for r in answerable_records if r["evidence_hit"]) / max(1, len(answerable_records)),
        "no_answer_accuracy": sum(1 for r in no_answer_records if r["status"] == "NOT_ENOUGH_EVIDENCE") / max(1, len(no_answer_records)),
        "average_latency": statistics.mean(r["latency_seconds"] for r in records) if records else 0.0,
    }
    output = {"summary": summary, "records": records}
    path = Path(args.results)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(output, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
