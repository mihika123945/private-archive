from __future__ import annotations
import argparse,json
from pathlib import Path
from app.database import MetadataRepository
from app.embeddings import HashEmbeddingProvider
from app.retrieval import HybridRetriever
def main():
    p=argparse.ArgumentParser(); p.add_argument("fixture",type=Path); p.add_argument("--db",type=Path,default=Path("data/metadata.db")); a=p.parse_args(); cases=json.loads(a.fixture.read_text(encoding="utf-8")); retriever=HybridRetriever(MetadataRepository(a.db),HashEmbeddingProvider()); passed=0
    for case in cases:
        evidence=retriever.search(case["question"],6); support=next((x for x in evidence if case["expected_document"].lower() in x.relative_path.lower() and (not case.get("expected_page") or x.page_number==case["expected_page"])),None); facts=case.get("expected_key_facts",[]); fact_hits={f:any(f.lower() in x.text.lower() for x in evidence) for f in facts}; ok=bool(support) and all(fact_hits.values()); passed+=ok; print(json.dumps({"question":case["question"],"retrieval_success":bool(support),"fact_hits":fact_hits,"citation":support.relative_path if support else None,"pass":ok},ensure_ascii=False))
    print(f"QA evidence pass: {passed}/{len(cases)}")
if __name__=="__main__": main()
