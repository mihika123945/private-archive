from __future__ import annotations
import argparse,json
from pathlib import Path
from app.database import MetadataRepository
from app.embeddings import HashEmbeddingProvider
from app.retrieval import HybridRetriever
def main():
    p=argparse.ArgumentParser(); p.add_argument("fixture",type=Path); p.add_argument("--db",type=Path,default=Path("data/metadata.db")); a=p.parse_args(); cases=json.loads(a.fixture.read_text(encoding="utf-8")); retriever=HybridRetriever(MetadataRepository(a.db),HashEmbeddingProvider()); reciprocal=[]
    for case in cases:
        results=retriever.search(case["question"],5); rank=next((i for i,r in enumerate(results,1) if case["expected_document"].lower() in r.relative_path.lower() and (not case.get("expected_page") or r.page_number==case["expected_page"])),None); reciprocal.append(1/rank if rank else 0); print(case["question"],"rank",rank)
    print({f"Recall@{k}":sum(v>=1/k for v in reciprocal)/len(cases) for k in (1,3,5)}|{"MRR":sum(reciprocal)/len(reciprocal)})
if __name__=="__main__": main()
