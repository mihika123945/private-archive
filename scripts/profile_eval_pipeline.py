from __future__ import annotations

import argparse
import json
import sqlite3
import time
import urllib.request
from pathlib import Path
from statistics import mean, median

from app.database import MetadataRepository
from app.embeddings import SentenceTransformerProvider
from app.llm import OllamaProvider
from app.llm.rag import RAGService, SYSTEM, route_query
from app.retrieval import HybridRetriever


def now() -> float:
    return time.perf_counter()


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(round((len(ordered) - 1) * pct)))
    return ordered[index]


def counts(db: sqlite3.Connection) -> dict[str, int]:
    names = ["documents", "parsed_documents", "document_sections", "chunks", "embeddings", "ocr_attempts"]
    return {name: db.execute(f"SELECT count(*) FROM {name}").fetchone()[0] for name in names}


def hit(case: dict, result: sqlite3.Row) -> bool:
    expected = case.get("expected_document")
    if not expected:
        return False
    expected = expected.lower()
    filename = result["filename"] if isinstance(result, dict) else result.filename
    relative_path = result["relative_path"] if isinstance(result, dict) else result.relative_path
    page_number = result["page_number"] if isinstance(result, dict) else result.page_number
    if expected not in filename.lower() and expected not in relative_path.lower():
        return False
    expected_page = case.get("expected_page")
    return not expected_page or page_number == expected_page


def assemble(question: str, results: list[sqlite3.Row], max_context_chars: int) -> tuple[str, int]:
    service = RAGService.__new__(RAGService)
    service.max_context = max_context_chars
    return RAGService.assemble(service, question, results), len(results)


def call_ollama(base_url: str, model: str, prompt: str, timeout: int, keep_alive: str) -> dict:
    payload = {
        "model": model,
        "prompt": prompt,
        "system": SYSTEM,
        "stream": False,
        "keep_alive": keep_alive,
        "options": {"temperature": 0.0},
    }
    request = urllib.request.Request(
        base_url.rstrip("/") + "/api/generate",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("fixture", type=Path)
    parser.add_argument("--db", type=Path, default=Path("data/metadata.db"))
    parser.add_argument("--mode", choices=["retrieval", "ollama"], default="retrieval")
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--ollama-limit", type=int, default=5)
    parser.add_argument("--model", default="llama3.2:3b")
    parser.add_argument("--base-url", default="http://127.0.0.1:11434")
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--max-context-chars", type=int, default=6000)
    parser.add_argument("--keep-alive", default="10m")
    parser.add_argument("--disable-router", action="store_true")
    args = parser.parse_args()

    cases = json.loads(args.fixture.read_text(encoding="utf-8"))
    db = sqlite3.connect(args.db)
    db.row_factory = sqlite3.Row
    before = counts(db)

    load_start = now()
    provider = SentenceTransformerProvider()
    model_load_seconds = now() - load_start
    retriever = HybridRetriever(MetadataRepository(args.db), provider)

    positives = [case for case in cases if case.get("expected_document")]
    reciprocal: list[float] = []
    retrieval_latencies: list[float] = []
    retrieved_successes: list[tuple[dict, list[dict], dict[str, float | int], str, int]] = []

    print(json.dumps({"event": "startup", "model": provider.name, "model_load_seconds": model_load_seconds, "model_loaded_once": True, "db_counts_before": before}, ensure_ascii=False))

    for case in cases:
        total_start = now()
        results = retriever.search(case["question"], args.top_k)
        timings = retriever.last_stats.__dict__.copy()
        assembly_start = now()
        prompt, context_chunks = assemble(case["question"], results, args.max_context_chars)
        timings["context_assembly_seconds"] = now() - assembly_start
        timings["total_retrieval_seconds"] = now() - total_start
        retrieval_latencies.append(float(timings["total_retrieval_seconds"]))

        rank = None
        if case.get("expected_document"):
            rank = next((i for i, result in enumerate(results, 1) if hit(case, result)), None)
            reciprocal.append(1 / rank if rank else 0)

        compact = [
            {
                "rank": i,
                "source": result.relative_path,
                "page": result.page_number,
                "sheet": result.sheet_name,
                "methods": result.methods,
            }
            for i, result in enumerate(results, 1)
        ]
        print(json.dumps({"event": "retrieval_question", "question": case["question"], "expected": case.get("expected_document"), "rank": rank, "timings": timings, "context_chunks": context_chunks, "context_chars": len(prompt), "top": compact}, ensure_ascii=False))
        if rank:
            retrieved_successes.append((case, results, timings, prompt, context_chunks))

    after_retrieval = counts(db)
    metrics = {
        "Recall@1": sum(v >= 1 for v in reciprocal) / len(positives),
        "Recall@3": sum(v >= 1 / 3 for v in reciprocal) / len(positives),
        "Recall@5": sum(v >= 1 / 5 for v in reciprocal) / len(positives),
        "MRR": sum(reciprocal) / len(reciprocal),
        "avg_retrieval_latency_seconds": mean(retrieval_latencies),
        "p50_retrieval_latency_seconds": median(retrieval_latencies),
        "p95_retrieval_latency_seconds": percentile(retrieval_latencies, 0.95),
        "sentence_transformer_loaded_once": True,
        "faiss_build_count": retriever.faiss_build_count,
        "faiss_built_once_per_startup": retriever.faiss_build_count == 1,
        "db_counts_after_retrieval": after_retrieval,
        "no_reparse_reocr_rechunk_reembed": before == after_retrieval,
    }
    print(json.dumps({"event": "retrieval_summary", **metrics}, ensure_ascii=False))

    if args.mode != "ollama":
        return

    selected = retrieved_successes[: args.ollama_limit]
    for case, results, timings, prompt, context_chunks in selected:
        route = route_query(case["question"])
        if route == "DOCUMENT_LOOKUP" and not args.disable_router:
            answer = RAGService(retriever, OllamaProvider(args.model), top_k=args.top_k, max_context_chars=args.max_context_chars).answer_from_retrieval(case["question"])
            print(json.dumps({
                "event": "routed_question",
                "question": case["question"],
                "route": route,
                "retrieval_latency_seconds": timings["total_seconds"],
                "context_chunks": context_chunks,
                "context_chars": len(prompt),
                "answer": answer.answer if answer else "",
            }, ensure_ascii=False))
            continue
        generation_start = now()
        response = call_ollama(args.base_url, args.model, prompt, args.timeout, args.keep_alive)
        generation_wall = now() - generation_start
        prompt_eval_seconds = response.get("prompt_eval_duration", 0) / 1_000_000_000 if response.get("prompt_eval_duration") else None
        eval_seconds = response.get("eval_duration", 0) / 1_000_000_000 if response.get("eval_duration") else None
        total_seconds = response.get("total_duration", 0) / 1_000_000_000 if response.get("total_duration") else None
        load_seconds = response.get("load_duration", 0) / 1_000_000_000 if response.get("load_duration") else None
        prompt_rate = (response.get("prompt_eval_count") / prompt_eval_seconds) if prompt_eval_seconds and response.get("prompt_eval_count") else None
        generation_rate = (response.get("eval_count") / eval_seconds) if eval_seconds and response.get("eval_count") else None
        expected = case.get("expected_document")
        correct_evidence = any(hit(case,result) for result in results) if expected else False
        citation = next((i for i,result in enumerate(results,1) if hit(case,result)),None) if expected else None
        print(json.dumps({
            "event": "ollama_question",
            "question": case["question"],
            "route": route,
            "retrieval_latency_seconds": timings["total_seconds"],
            "context_assembly_seconds": timings["context_assembly_seconds"],
            "ollama_wall_seconds": generation_wall,
            "ollama_total_duration_seconds": total_seconds,
            "ollama_load_duration_seconds": load_seconds,
            "ollama_prompt_eval_seconds": prompt_eval_seconds,
            "ollama_generation_seconds": eval_seconds,
            "prompt_eval_count": response.get("prompt_eval_count"),
            "eval_count": response.get("eval_count"),
            "prompt_tokens_per_second": prompt_rate,
            "generation_tokens_per_second": generation_rate,
            "context_chunks": context_chunks,
            "context_chars": len(prompt),
            "approx_context_tokens": round(len(prompt) / 4),
            "correct_evidence_retrieved": correct_evidence,
            "citation_correct": citation is not None and f"[{citation}]" in response.get("response",""),
            "answer": response.get("response", ""),
        }, ensure_ascii=False))

    after_ollama = counts(db)
    print(json.dumps({"event": "ollama_summary", "db_counts_after_ollama": after_ollama, "no_reparse_reocr_rechunk_reembed": before == after_ollama}, ensure_ascii=False))


if __name__ == "__main__":
    main()
