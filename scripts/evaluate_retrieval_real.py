from __future__ import annotations

import argparse
import json
from pathlib import Path

from app.database import MetadataRepository
from app.embeddings import SentenceTransformerProvider
from app.retrieval import HybridRetriever


def hit(case: dict, result) -> bool:
    expected = case.get("expected_document")
    if not expected:
        return False
    if expected.lower() not in result.relative_path.lower() and expected.lower() not in result.filename.lower():
        return False
    expected_page = case.get("expected_page")
    if expected_page and result.page_number != expected_page:
        return False
    return True


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("fixture", type=Path)
    parser.add_argument("--db", type=Path, default=Path("data/metadata.db"))
    parser.add_argument("--top-k", type=int, default=5)
    args = parser.parse_args()

    cases = json.loads(args.fixture.read_text(encoding="utf-8"))
    positive = [case for case in cases if case.get("expected_document")]
    retriever = HybridRetriever(MetadataRepository(args.db), SentenceTransformerProvider())
    reciprocal: list[float] = []
    failures = []

    for case in positive:
        results = retriever.search(case["question"], args.top_k)
        rank = next((i for i, result in enumerate(results, 1) if hit(case, result)), None)
        reciprocal.append(1 / rank if rank else 0)
        top = [
            {
                "rank": i,
                "source": result.relative_path,
                "page": result.page_number,
                "sheet": result.sheet_name,
                "methods": result.methods,
            }
            for i, result in enumerate(results, 1)
        ]
        print(json.dumps({"question": case["question"], "expected": case["expected_document"], "rank": rank, "top": top}, ensure_ascii=False))
        if not rank:
            failures.append({"case": case, "top": top})

    metrics = {
        "Recall@1": sum(v >= 1 for v in reciprocal) / len(positive),
        "Recall@3": sum(v >= 1 / 3 for v in reciprocal) / len(positive),
        "Recall@5": sum(v >= 1 / 5 for v in reciprocal) / len(positive),
        "MRR": sum(reciprocal) / len(reciprocal),
    }
    print(json.dumps(metrics, ensure_ascii=False))
    if failures:
        print("FAILURES")
        for failure in failures:
            print(json.dumps(failure, ensure_ascii=False))


if __name__ == "__main__":
    main()
