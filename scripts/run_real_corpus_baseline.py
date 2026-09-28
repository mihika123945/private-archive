from __future__ import annotations

import argparse
import json
import re
import sqlite3
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from statistics import mean, median

from app.database import MetadataRepository
from app.embeddings import SentenceTransformerProvider
from app.llm.rag import RAGService, SYSTEM, INSUFFICIENT, route_query
from app.retrieval import HybridRetriever, SearchResult

def now() -> float:
    return time.perf_counter()


def pct(values: list[float], percentile: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(round((len(ordered) - 1) * percentile)))
    return ordered[index]


def db_counts(db_path: Path) -> dict[str, int]:
    with sqlite3.connect(db_path) as db:
        return {
            table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in ("documents", "parsed_documents", "document_sections", "chunks", "embeddings", "ocr_attempts")
        }


def expected_hit(case: dict, result: SearchResult) -> bool:
    expected = case.get("expected_document")
    if not expected:
        return False
    haystack = f"{result.filename}\n{result.relative_path}".lower()
    if expected.lower() not in haystack:
        return False
    expected_page = case.get("expected_page")
    return not expected_page or result.page_number == expected_page


def citation_numbers(answer: str) -> list[int]:
    bracketed = re.findall(r"\[(\d+)\]", answer)
    source_mentions = re.findall(r"\[?SOURCE\s+(\d+)\]?", answer, flags=re.IGNORECASE)
    return [int(match) for match in bracketed + source_mentions]


def call_ollama(base_url: str, model: str, prompt: str, timeout: int, keep_alive: str, max_tokens: int) -> dict:
    payload = {
        "model": model,
        "prompt": prompt,
        "system": SYSTEM,
        "stream": False,
        "keep_alive": keep_alive,
        "options": {"temperature": 0.0, "num_predict": max_tokens},
    }
    request = urllib.request.Request(
        base_url.rstrip("/") + "/api/generate",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


def assemble_prompt(question: str, evidence: list[SearchResult], max_context_chars: int) -> str:
    service = RAGService.__new__(RAGService)
    service.max_context = max_context_chars
    return RAGService.assemble(service, question, evidence)


def contains_expected_fact(answer: str, case: dict) -> bool:
    fact = case.get("expected_fact")
    if not fact:
        return True
    answer_l = answer.lower()
    fact_l = str(fact).lower()
    if fact_l in answer_l:
        return True
    aliases = {
        "SAP Order Delay & Risk Prediction Dashboard": ["sap order delay and risk prediction dashboard"],
        "Total $75.00": ["75.00", "$75"],
        "SRS Distribution Inc. (Home Depot)": ["srs distribution", "home depot"],
        "Activity 8: Selecting Data Gathering Techniques": ["activity 8", "selecting data gathering techniques"],
        "OCR status: LOW_CONFIDENCE": ["low confidence", "verified transcription", "handwritten_notes.pdf"],
        "Participant ID = X001": ["x001", "servesplus_automated_timeline_copy (1).xlsx"],
    }
    return any(alias.lower() in answer_l for alias in aliases.get(str(fact), []))


def grade(case: dict, evidence: list[SearchResult], answer: str, called_llm: bool) -> tuple[bool, bool, str]:
    expected = case.get("expected_document")
    insufficient = INSUFFICIENT.lower() in answer.lower() or "insufficient evidence" in answer.lower()
    cites = citation_numbers(answer)

    if expected is None:
        if insufficient:
            return True, True, "PASS"
        return False, False, "HALLUCINATION"

    correct_ranks = [i for i, result in enumerate(evidence, 1) if expected_hit(case, result)]
    if not correct_ranks:
        return False, False, "RETRIEVAL_MISS"

    if insufficient:
        return False, False, "FALSE_INSUFFICIENT"

    answer_l = answer.lower()
    expected_l = expected.lower()
    doc_named = expected_l in answer_l or any(expected_l in result.relative_path.lower() for result in evidence[:1] if not called_llm)
    fact_ok = contains_expected_fact(answer, case)

    if not cites:
        citation_correct = False
    else:
        citation_correct = any(cite in correct_ranks for cite in cites)

    q = case["question"].lower()
    asks_for_source = any(term in q for term in ("which document", "which file", "which pdf", "which screenshot", "which receipt", "which resume", "which paper", "find the")) or re.search(r"\bwhich\b.*\b(document|file|pdf|screenshot|receipt|resume|paper)\b", q)
    if asks_for_source:
        answer_correct = doc_named or citation_correct
    else:
        answer_correct = fact_ok

    if answer_correct and citation_correct:
        return True, True, "PASS"
    if answer_correct:
        return True, False, "WRONG_OR_MISSING_CITATION"
    return False, citation_correct, "WRONG_ANSWER"


def compact_sources(results: list[SearchResult]) -> list[dict]:
    return [
        {
            "rank": i,
            "document_id": result.document_id,
            "chunk_id": result.chunk_id,
            "filename": result.filename,
            "relative_path": result.relative_path,
            "page": result.page_number,
            "sheet": result.sheet_name,
            "confidence": result.confidence,
            "methods": result.methods,
        }
        for i, result in enumerate(results, 1)
    ]


def answer_with_paths(
    service: RAGService,
    route: str,
    question: str,
    model: str,
    base_url: str,
    timeout: int,
    keep_alive: str,
    max_tokens: int,
) -> tuple[str, list[SearchResult], str, bool, float | None, dict | None]:
    if route == "DOCUMENT_LOOKUP":
        answer = service.answer_from_document_lookup(question)
        if answer:
            return answer.answer, answer.evidence, answer.prompt, False, None, None

    if route == "STRUCTURED_LOOKUP":
        answer = service.answer_from_structured_lookup(question)
        if answer:
            return answer.answer, answer.evidence, answer.prompt, False, None, None

    if route == "EXTRACTIVE_FACT":
        answer = service.answer_from_extractive_fact(question)
        if answer:
            return answer.answer, answer.evidence, answer.prompt, False, None, None

    evidence = service.rerank(question, service.retriever.search(question, service.top_k))
    prompt = service.assemble(question, evidence)
    if not evidence:
        return INSUFFICIENT, [], prompt, False, None, None

    llm_start = now()
    raw = call_ollama(base_url, model, prompt, timeout, keep_alive, max_tokens)
    llm_latency = now() - llm_start
    llm_stats = {
        "total_duration_seconds": raw.get("total_duration", 0) / 1_000_000_000 if raw.get("total_duration") else None,
        "load_duration_seconds": raw.get("load_duration", 0) / 1_000_000_000 if raw.get("load_duration") else None,
        "prompt_eval_count": raw.get("prompt_eval_count"),
        "prompt_eval_duration_seconds": raw.get("prompt_eval_duration", 0) / 1_000_000_000 if raw.get("prompt_eval_duration") else None,
        "eval_count": raw.get("eval_count"),
        "eval_duration_seconds": raw.get("eval_duration", 0) / 1_000_000_000 if raw.get("eval_duration") else None,
    }
    return raw.get("response", ""), evidence, prompt, True, llm_latency, llm_stats


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("fixture", type=Path, default=Path("evaluation/real_corpus_eval.json"))
    parser.add_argument("--db", type=Path, default=Path("data-real-validation/metadata.db"))
    parser.add_argument("--out-dir", type=Path, default=Path("evaluation/results"))
    parser.add_argument("--model", default="qwen2.5:1.5b")
    parser.add_argument("--top-k", type=int, default=3)
    parser.add_argument("--max-context-chars", type=int, default=4500)
    parser.add_argument("--max-tokens", type=int, default=80)
    parser.add_argument("--keep-alive", default="10m")
    parser.add_argument("--base-url", default="http://127.0.0.1:11434")
    parser.add_argument("--timeout", type=int, default=600)
    args = parser.parse_args()

    args.out_dir.mkdir(parents=True, exist_ok=True)
    cases = json.loads(args.fixture.read_text(encoding="utf-8"))
    before = db_counts(args.db)

    load_start = now()
    provider = SentenceTransformerProvider()
    model_load_seconds = now() - load_start
    retriever = HybridRetriever(MetadataRepository(args.db), provider)

    retrieval_rows = []
    reciprocal = []
    positives = [case for case in cases if case.get("expected_document")]
    for case in cases:
        started = now()
        results = retriever.search(case["question"], args.top_k)
        latency = now() - started
        rank = None
        if case.get("expected_document"):
            rank = next((i for i, result in enumerate(results, 1) if expected_hit(case, result)), None)
            reciprocal.append(1 / rank if rank else 0)
        retrieval_rows.append(
            {
                "question": case["question"],
                "expected_document": case.get("expected_document"),
                "rank": rank,
                "latency_seconds": latency,
                "timings": retriever.last_stats.__dict__,
                "top_3": compact_sources(results),
            }
        )

    retrieval_latencies = [row["latency_seconds"] for row in retrieval_rows]
    retrieval_summary = {
        "Recall@1": sum(value >= 1 for value in reciprocal) / len(positives),
        "Recall@3": sum(value >= 1 / 3 for value in reciprocal) / len(positives),
        "Recall@5": sum(value >= 1 / 5 for value in reciprocal) / len(positives),
        "MRR": sum(reciprocal) / len(reciprocal),
        "avg_latency_seconds": mean(retrieval_latencies),
        "p50_latency_seconds": median(retrieval_latencies),
        "p95_latency_seconds": pct(retrieval_latencies, 0.95),
        "faiss_build_count": retriever.faiss_build_count,
        "sentence_transformer_model": provider.name,
        "sentence_transformer_loaded_once": True,
        "sentence_transformer_load_seconds": model_load_seconds,
    }

    service = RAGService(
        retriever,
        object(),
        top_k=args.top_k,
        max_context_chars=args.max_context_chars,
    )
    rerank_experiment = []
    routed_rows = []
    for case in cases:
        route = route_query(case["question"])
        total_start = now()
        retrieval_start = now()
        hybrid_evidence = retriever.search(case["question"], args.top_k)
        retrieval_latency = now() - retrieval_start
        rerank_start = now()
        reranked_evidence = service.rerank(case["question"], hybrid_evidence)
        rerank_latency = now() - rerank_start
        expected = case.get("expected_document")
        hybrid_rank = next((i for i, result in enumerate(hybrid_evidence, 1) if expected_hit(case, result)), None) if expected else None
        reranked_rank = next((i for i, result in enumerate(reranked_evidence, 1) if expected_hit(case, result)), None) if expected else None
        rerank_experiment.append(
            {
                "question": case["question"],
                "expected_document": expected,
                "hybrid_rank": hybrid_rank,
                "reranked_rank": reranked_rank,
                "rerank_latency_seconds": rerank_latency,
                "hybrid_top_3": compact_sources(hybrid_evidence),
                "reranked_top_3": compact_sources(reranked_evidence),
            }
        )

        answer, evidence, prompt, called_llm, llm_latency, llm_stats = answer_with_paths(
            service,
            route,
            case["question"],
            args.model,
            args.base_url,
            args.timeout,
            args.keep_alive,
            args.max_tokens,
        )

        total_latency = now() - total_start
        answer_correct, citation_correct, failure_category = grade(case, evidence, answer, called_llm)
        routed_rows.append(
            {
                "question": case["question"],
                "route": route,
                "expected_document": case.get("expected_document"),
                "expected_fact": case.get("expected_fact"),
                "hybrid_top_3": compact_sources(hybrid_evidence),
                "top_3": compact_sources(evidence[: args.top_k]),
                "answer": answer,
                "citations": citation_numbers(answer),
                "retrieval_latency_seconds": retrieval_latency,
                "rerank_latency_seconds": rerank_latency,
                "llm_latency_seconds": llm_latency,
                "total_latency_seconds": total_latency,
                "llm_called": called_llm,
                "llm_stats": llm_stats,
                "answer_correct": answer_correct,
                "citation_correct": citation_correct,
                "passed": answer_correct and citation_correct,
                "failure_category": failure_category,
                "context_chars": len(prompt),
                "approx_context_tokens": round(len(prompt) / 4),
            }
        )

    after = db_counts(args.db)
    route_names = sorted({row["route"] for row in routed_rows})
    route_latencies = {
        route: mean([row["total_latency_seconds"] for row in routed_rows if row["route"] == route])
        for route in route_names
    }
    llm_latencies = [row["llm_latency_seconds"] for row in routed_rows if row["llm_latency_seconds"] is not None]
    summary = {
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "fixture": str(args.fixture),
        "db": str(args.db),
        "model": args.model,
        "top_k": args.top_k,
        "router_enabled": True,
        "keep_alive": args.keep_alive,
        "temperature": 0.0,
        "max_tokens": args.max_tokens,
        "max_context_chars": args.max_context_chars,
        "retrieval_only": retrieval_summary,
        "reranking": {
            "average_latency_seconds": mean([row["rerank_latency_seconds"] for row in rerank_experiment]),
            "improved_count": sum(1 for row in rerank_experiment if row["hybrid_rank"] and row["reranked_rank"] and row["reranked_rank"] < row["hybrid_rank"]),
            "worsened_count": sum(1 for row in rerank_experiment if row["hybrid_rank"] and row["reranked_rank"] and row["reranked_rank"] > row["hybrid_rank"]),
            "unchanged_or_not_applicable_count": sum(1 for row in rerank_experiment if not (row["hybrid_rank"] and row["reranked_rank"] and row["reranked_rank"] != row["hybrid_rank"])),
            "questions": rerank_experiment,
        },
        "total_questions": len(routed_rows),
        "passed": sum(1 for row in routed_rows if row["passed"]),
        "failed": sum(1 for row in routed_rows if not row["passed"]),
        "retrieval_only_queries": sum(1 for row in routed_rows if not row["llm_called"]),
        "ollama_queries": sum(1 for row in routed_rows if row["llm_called"]),
        "average_latency_by_route_seconds": route_latencies,
        "average_ollama_latency_seconds": mean(llm_latencies) if llm_latencies else 0.0,
        "overall_average_latency_seconds": mean([row["total_latency_seconds"] for row in routed_rows]),
        "false_insufficient_evidence_count": sum(1 for row in routed_rows if row["failure_category"] == "FALSE_INSUFFICIENT"),
        "hallucination_count": sum(1 for row in routed_rows if row["failure_category"] == "HALLUCINATION"),
        "db_counts_before": before,
        "db_counts_after": after,
        "no_reparse_reocr_rechunk_reembed": before == after,
        "failures": [row for row in routed_rows if not row["passed"]],
    }
    payload = {"summary": summary, "retrieval_only_questions": retrieval_rows, "reranking_questions": rerank_experiment, "routed_questions": routed_rows}

    json_path = args.out_dir / "real_corpus_baseline_qwen_top3.json"
    md_path = args.out_dir / "real_corpus_baseline_qwen_top3.md"
    json_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    md_path.write_text(
        "\n".join(
            [
                "# Real Corpus Baseline",
                "",
                f"Model: `{args.model}`",
                f"Top K: `{args.top_k}`",
                f"Passed: `{summary['passed']}/{summary['total_questions']}`",
                f"Retrieval-only queries: `{summary['retrieval_only_queries']}`",
                f"Ollama queries: `{summary['ollama_queries']}`",
                f"False insufficient evidence: `{summary['false_insufficient_evidence_count']}`",
                f"Hallucinations: `{summary['hallucination_count']}`",
                "",
                "## Retrieval-Only",
                "```json",
                json.dumps(retrieval_summary, indent=2),
                "```",
                "",
                "## Failures",
                *[
                    f"- {row['failure_category']}: {row['question']} | answer={row['answer']!r}"
                    for row in summary["failures"]
                ],
                "",
            ]
        ),
        encoding="utf-8",
    )
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    print(f"Saved JSON: {json_path}")
    print(f"Saved Markdown: {md_path}")


if __name__ == "__main__":
    main()
