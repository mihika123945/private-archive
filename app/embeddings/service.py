from __future__ import annotations
import numpy as np
from app.database import KnowledgeRepository,MetadataRepository
class EmbeddingService:
    def __init__(self,metadata:MetadataRepository,provider,batch_size:int=64): self.metadata=metadata; self.provider=provider; self.batch_size=batch_size; KnowledgeRepository(metadata).initialize()
    def run(self,document_ids:set[str]|None=None)->tuple[int,int]:
        with self.metadata.connect() as db:
            params=[self.provider.name,self.provider.version]
            doc_filter=""
            if document_ids:
                doc_filter=f" AND c.document_id IN ({','.join('?' for _ in document_ids)})"
                params.extend(document_ids)
            rows=db.execute(f"""SELECT c.* FROM chunks c LEFT JOIN embeddings e ON e.chunk_id=c.chunk_id AND e.model_name=? AND e.model_version=? WHERE (e.chunk_id IS NULL OR e.text_hash<>c.text_hash){doc_filter} ORDER BY c.chunk_id""",params).fetchall(); created=0
            for start in range(0,len(rows),self.batch_size):
                batch=rows[start:start+self.batch_size]; vectors=self.provider.encode([r["text"] for r in batch]); db.executemany("INSERT OR REPLACE INTO embeddings(chunk_id,model_name,model_version,text_hash,dimension,vector) VALUES(?,?,?,?,?,?)",[(r["chunk_id"],self.provider.name,self.provider.version,r["text_hash"],len(v),np.asarray(v,dtype="float32").tobytes()) for r,v in zip(batch,vectors)]); created+=len(batch)
            update_filter=""
            update_params=[]
            if document_ids:
                update_filter=f" AND document_id IN ({','.join('?' for _ in document_ids)})"
                update_params=list(document_ids)
            db.execute(f"UPDATE chunks SET progressive_state='FULLY_INDEXED' WHERE processing_level='FULL_INDEX'{update_filter}",update_params)
            db.execute(f"UPDATE document_sources SET progressive_state='FULLY_INDEXED' WHERE processing_level='FULL_INDEX' AND document_id IN (SELECT DISTINCT document_id FROM chunks){update_filter}",update_params)
            db.execute(f"UPDATE source_items SET progressive_state='FULLY_INDEXED' WHERE processing_level='FULL_INDEX' AND document_id IN (SELECT DISTINCT document_id FROM chunks){update_filter}",update_params)
            db.execute(f"UPDATE documents SET progressive_state='FULLY_INDEXED' WHERE processing_level='FULL_INDEX' AND document_id IN (SELECT DISTINCT document_id FROM chunks){update_filter}",update_params)
            return created,len(rows)-created
