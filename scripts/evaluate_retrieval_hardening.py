from __future__ import annotations

import argparse
import json
import re
import statistics
import time
from pathlib import Path

from app.database import MetadataRepository
from app.embeddings import HashEmbeddingProvider, SentenceTransformerProvider
from app.retrieval import HybridRetriever


STOP = {"the", "and", "for", "with", "from", "that", "this", "your", "about", "into", "where"}


def terms(text: str) -> list[str]:
    return [token.lower() for token in re.findall(r"[A-Za-z][A-Za-z0-9]+|\d+(?:\.\d+)?", text) if token.lower() not in STOP]


def phrase_from_text(text: str) -> str:
    cleaned = " ".join(text.split())
    sentences = re.split(r"(?<=[.!?])\s+", cleaned)
    candidates = [sentence for sentence in sentences if len(terms(sentence)) >= 5 and 40 <= len(sentence) <= 220]
    return (candidates[0] if candidates else cleaned[:180]).strip()


def question_from_phrase(phrase: str) -> str:
    selected = terms(phrase)[:8]
    if not selected:
        return "Find the indexed evidence for this item."
    return "Find evidence about " + " ".join(selected) + "."


def build_eval(repository: MetadataRepository, limit: int = 40) -> list[dict]:
    with repository.connect() as db:
        rows = db.execute("""SELECT c.document_id,c.filename,c.relative_path,c.extension,c.text,ds.connector_type,s.section_type
            FROM chunks c
            LEFT JOIN document_sources ds ON ds.source_id=(SELECT source_id FROM document_sources WHERE document_id=c.document_id AND availability_status='AVAILABLE' ORDER BY absolute_path LIMIT 1)
            LEFT JOIN document_sections s ON s.section_id=c.section_id
            WHERE length(c.text)>=80
              AND COALESCE(c.ocr_state,'HIGH_CONFIDENCE') NOT IN ('LOW_CONFIDENCE','NEEDS_REVIEW','FAILED')
            ORDER BY ds.connector_type,c.extension,c.filename,c.chunk_index""").fetchall()
    selected = []
    buckets = {}
    for row in rows:
        key = (row["connector_type"] or "local", row["extension"] or "", row["section_type"] or "")
        if buckets.get(key, 0) >= 3:
            continue
        phrase = phrase_from_text(row["text"])
        if len(terms(phrase)) < 5:
            continue
        selected.append({
            "question": question_from_phrase(phrase),
            "expected_document": row["filename"],
            "expected_section": row["section_type"],
            "expected_answer_bearing_text": phrase,
            "answerable": True,
            "connector_type": row["connector_type"] or "local",
            "extension": row["extension"] or "",
        })
        buckets[key] = buckets.get(key, 0) + 1
        if len(selected) >= limit:
            break
    no_answer_count = max(3, limit // 10)
    for index in range(no_answer_count):
        selected.append({
            "question": f"Find evidence for non-existent archive sentinel {index + 1} zxqv-not-present.",
            "expected_document": None,
            "expected_section": None,
            "expected_answer_bearing_text": "zxqv-not-present",
            "answerable": False,
            "connector_type": "none",
            "extension": "",
        })
    return selected


def contains_phrase(results, phrase: str) -> bool:
    needle = " ".join(phrase.lower().split())
    return any(needle in " ".join(result.text.lower().split()) for result in results)


def expected_doc_rank(results, expected_document: str | None) -> int | None:
    if not expected_document:
        return None
    for index, result in enumerate(results, start=1):
        if result.filename == expected_document:
            return index
    return None


def metrics(records: list[dict], mode: str) -> dict:
    answerable = [r for r in records if r["answerable"]]
    no_answer = [r for r in records if not r["answerable"]]
    latencies = [r[f"{mode}_latency"] for r in records]
    def recall_at(k: int) -> float:
        return sum(1 for r in answerable if r[f"{mode}_doc_rank"] and r[f"{mode}_doc_rank"] <= k) / max(1, len(answerable))
    def answer_recall_at(k: int) -> float:
        return sum(1 for r in answerable if r[f"{mode}_answer_bearing_at_{k}"]) / max(1, len(answerable))
    reciprocal = [1 / r[f"{mode}_doc_rank"] for r in answerable if r[f"{mode}_doc_rank"]]
    no_answer_ok = sum(1 for r in no_answer if not r[f"{mode}_answer_bearing_at_5"]) / max(1, len(no_answer))
    heading_only = sum(1 for r in answerable if r[f"{mode}_heading_only_top"]) / max(1, len(answerable))
    duplicate_rate = statistics.mean(r[f"{mode}_duplicate_rate"] for r in records) if records else 0.0
    avg_chars = statistics.mean(r[f"{mode}_evidence_chars"] for r in records) if records else 0.0
    return {
        "recall@1": recall_at(1),
        "recall@3": recall_at(3),
        "recall@5": recall_at(5),
        "mrr": statistics.mean(reciprocal) if reciprocal else 0.0,
        "answer_bearing_recall@1": answer_recall_at(1),
        "answer_bearing_recall@3": answer_recall_at(3),
        "answer_bearing_recall@5": answer_recall_at(5),
        "heading_only_failure_rate": heading_only,
        "no_answer_accuracy": no_answer_ok,
        "duplicate_evidence_rate": duplicate_rate,
        "average_evidence_chars": avg_chars,
        "average_latency": statistics.mean(latencies) if latencies else 0.0,
    }


def evaluate(repository: MetadataRepository, eval_set: list[dict], provider_name: str) -> dict:
    provider = SentenceTransformerProvider() if provider_name == "sentence-transformer" else HashEmbeddingProvider()
    retriever = HybridRetriever(repository, provider)
    records = []
    for case in eval_set:
        tick = time.perf_counter()
        raw = retriever.search(case["question"], 5)
        raw_latency = time.perf_counter() - tick
        tick = time.perf_counter()
        after = retriever.expand_context(raw)
        after_latency = raw_latency + (time.perf_counter() - tick)
        phrase = case["expected_answer_bearing_text"]
        raw_docs = [r.filename for r in raw]
        after_docs = [r.filename for r in after]
        raw_unique = len(set((r.document_id, r.text[:120]) for r in raw))
        after_unique = len(set((r.document_id, r.text[:120]) for r in after))
        record = {
            **case,
            "before_top_docs": raw_docs,
            "after_top_docs": after_docs,
            "before_doc_rank": expected_doc_rank(raw, case["expected_document"]),
            "after_doc_rank": expected_doc_rank(after, case["expected_document"]),
            "before_answer_bearing_at_1": contains_phrase(raw[:1], phrase) if case["answerable"] else False,
            "before_answer_bearing_at_3": contains_phrase(raw[:3], phrase) if case["answerable"] else False,
            "before_answer_bearing_at_5": contains_phrase(raw[:5], phrase) if case["answerable"] else False,
            "after_answer_bearing_at_1": contains_phrase(after[:1], phrase) if case["answerable"] else False,
            "after_answer_bearing_at_3": contains_phrase(after[:3], phrase) if case["answerable"] else False,
            "after_answer_bearing_at_5": contains_phrase(after[:5], phrase) if case["answerable"] else False,
            "before_heading_only_top": bool(raw and len(raw[0].text) < 120 and "\n" not in raw[0].text),
            "after_heading_only_top": bool(after and len(after[0].text) < 120 and "\n" not in after[0].text),
            "before_duplicate_rate": 1 - raw_unique / max(1, len(raw)),
            "after_duplicate_rate": 1 - after_unique / max(1, len(after)),
            "before_evidence_chars": sum(len(r.text) for r in raw),
            "after_evidence_chars": sum(len(r.text) for r in after),
            "before_latency": raw_latency,
            "after_latency": after_latency,
        }
        records.append(record)
    return {
        "provider": provider_name,
        "total_questions": len(eval_set),
        "file_types_represented": sorted({case["extension"] or "(none)" for case in eval_set}),
        "sources_represented": sorted({case["connector_type"] for case in eval_set}),
        "before": metrics(records, "before"),
        "after": metrics(records, "after"),
        "records": records,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default="data/metadata.db")
    parser.add_argument("--eval", default="evaluation/retrieval_hardening_eval.json")
    parser.add_argument("--results", default="evaluation/results/retrieval_hardening_results.json")
    parser.add_argument("--provider", choices=["hash", "sentence-transformer"], default="hash")
    args = parser.parse_args()
    repository = MetadataRepository(Path(args.db))
    repository.initialize()
    eval_path = Path(args.eval)
    if eval_path.exists():
        eval_set = json.loads(eval_path.read_text(encoding="utf-8"))
    else:
        eval_set = build_eval(repository, 40)
        eval_path.parent.mkdir(parents=True, exist_ok=True)
        eval_path.write_text(json.dumps(eval_set, indent=2, ensure_ascii=False), encoding="utf-8")
    result = evaluate(repository, eval_set, args.provider)
    result_path = Path(args.results)
    result_path.parent.mkdir(parents=True, exist_ok=True)
    result_path.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({k: result[k] for k in ("total_questions", "file_types_represented", "sources_represented", "before", "after")}, indent=2))


if __name__ == "__main__":
    main()
