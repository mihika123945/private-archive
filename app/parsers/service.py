from __future__ import annotations
import json
import time
from pathlib import Path
from app.database.knowledge import KnowledgeRepository
from app.database.repository import MetadataRepository
from app.parsers.pdf_parser import PDFIncorrectPasswordError, PDFPasswordRequiredError
from app.parsers.registry import ParserRegistry
class ParseWorker:
    def __init__(self,metadata:MetadataRepository,registry:ParserRegistry): self.metadata=metadata; self.knowledge=KnowledgeRepository(metadata); self.registry=registry; self.knowledge.initialize()
    def run(self,limit:int=100,document_ids:set[str]|None=None)->dict[str,int|float]:
        parsed=skipped=failed=0; started=time.perf_counter()
        for job in self.knowledge.next_parse_jobs(limit,document_ids):
            self.knowledge.claim(job["job_id"])
            try:
                source=self.metadata.preferred_source(job["document_id"])
                if source is None: raise FileNotFoundError("No available source")
                parser=self.registry.get(Path(source["absolute_path"])); content_hash=source["canonical_hash"]
                if hasattr(parser,"set_source_metadata"):
                    try: parser.set_source_metadata(json.loads(source["metadata_json"] or "{}"))
                    except Exception: parser.set_source_metadata({})
                if self.knowledge.parsed_current(job["document_id"],parser.version,content_hash,parser.name):
                    skipped+=1; continue
                tick=time.perf_counter(); result=parser.parse(Path(source["absolute_path"]),job["document_id"]); self.knowledge.save_parsed(result,content_hash,time.perf_counter()-tick); parsed+=1
            except (PDFPasswordRequiredError, PDFIncorrectPasswordError) as error:
                self.knowledge.password_required(job["job_id"],error)
                failed+=1
            except Exception as error: self.knowledge.fail_job(job["job_id"],error); failed+=1
        return {"parsed":parsed,"skipped":skipped,"failed":failed,"seconds":time.perf_counter()-started}
