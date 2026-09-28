from __future__ import annotations

import argparse
import json
from pathlib import Path

from app.database import MetadataRepository
from app.embeddings import SentenceTransformerProvider
from app.llm import OllamaProvider, RAGService
from app.retrieval import HybridRetriever


INSUFFICIENT = "I could not find sufficient evidence in the indexed archive to answer this question."


def source_hit(case: dict, result) -> bool:
    expected = case.get("expected_document")
    if not expected:
        return False
    expected = expected.lower()
    if expected not in result.filename.lower() and expected not in result.relative_path.lower():
        return False
    expected_page = case.get("expected_page")
    if expected_page and result.page_number != expected_page:
        return False
    return True


def answer_has_fact(case: dict, answer: str) -> bool | None:
    fact = case.get("expected_fact")
    if not fact:
        return None
    key_terms = [part.strip().lower() for part in str(fact).replace("&", " ").replace("=", " ").split() if len(part.strip()) > 2]
    answer_lower = answer.lower()
    return any(term in answer_lower for term in key_terms[:4])


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("fixture", type=Path)
    parser.add_argument("--db", type=Path, default=Path("data/metadata.db"))
    parser.add_argument("--model", default="llama3.2:3b")
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--negative-limit", type=int, default=3)
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--max-context-chars", type=int, default=6000)
    args = parser.parse_args()

    cases = json.loads(args.fixture.read_text(encoding="utf-8"))
    positives = [case for case in cases if case.get("expected_document")][: args.limit]
    negatives = [case for case in cases if not case.get("expected_document")][: args.negative_limit]

    retriever = HybridRetriever(MetadataRepository(args.db), SentenceTransformerProvider())
    ollama = OllamaProvider(args.model, timeout=args.timeout)
    ok, message = ollama.health_check()
    print(json.dumps({"ollama_running": ok, "model": args.model, "health_check": message}, ensure_ascii=False))
    if not ok:
        raise SystemExit(1)

    rag = RAGService(retriever, ollama, max_context_chars=args.max_context_chars)
    correct_answers = 0
    correct_citations = 0
    negatives_ok = 0

    for case in positives:
        response = rag.answer(case["question"])
        retrieved = any(source_hit(case, item) for item in response.evidence)
        citation = next((i for i, item in enumerate(response.evidence, 1) if source_hit(case, item)), None)
        citation_correct = citation is not None and f"[{citation}]" in response.answer
        fact_ok = answer_has_fact(case, response.answer)
        answer_correct = bool(retrieved and (fact_ok is None or fact_ok))
        correct_answers += int(answer_correct)
        correct_citations += int(citation_correct)
        print(json.dumps({
            "question": case["question"],
            "correct_evidence_retrieved": retrieved,
            "answer_correct": answer_correct,
            "citation_correct": citation_correct,
            "insufficient_evidence_behavior_correct": "NA",
            "answer": response.answer,
            "expected_document": case["expected_document"],
        }, ensure_ascii=False))

    for case in negatives:
        response = rag.answer(case["question"])
        insufficient = INSUFFICIENT.lower() in response.answer.lower()
        negatives_ok += int(insufficient)
        print(json.dumps({
            "question": case["question"],
            "correct_evidence_retrieved": False,
            "answer_correct": insufficient,
            "citation_correct": "NA",
            "insufficient_evidence_behavior_correct": insufficient,
            "answer": response.answer,
            "expected_document": None,
        }, ensure_ascii=False))

    print(json.dumps({
        "questions_tested": len(positives) + len(negatives),
        "positive_questions": len(positives),
        "correct_answers": correct_answers,
        "correct_citations": correct_citations,
        "negative_questions": len(negatives),
        "negative_insufficient_evidence_correct": negatives_ok,
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
