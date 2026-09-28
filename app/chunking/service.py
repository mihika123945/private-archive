from __future__ import annotations
import hashlib,uuid
from app.database import KnowledgeRepository,MetadataRepository
class ChunkingService:
    version="1.1"
    min_useful_chars=80
    def __init__(self,metadata:MetadataRepository,max_chars:int=1200,overlap:int=150,min_ocr_quality:float=0.55): self.metadata=metadata; self.knowledge=KnowledgeRepository(metadata); self.max_chars=max_chars; self.overlap=overlap; self.min_ocr_quality=min_ocr_quality; self.knowledge.initialize()
    @classmethod
    def current_fingerprint(cls,max_chars:int=1200,overlap:int=150,min_ocr_quality:float=0.55,metadata_only:bool=False)->str:
        suffix=":metadata" if metadata_only else ""
        return f"{cls.version}:max{max_chars}:overlap{overlap}:ocr{min_ocr_quality:.2f}{suffix}"
    def fingerprint(self,metadata_only:bool=False)->str:
        return self.current_fingerprint(self.max_chars,self.overlap,self.min_ocr_quality,metadata_only)
    def _split(self,text:str)->list[str]:
        paragraphs=[p.strip() for p in text.split("\n\n") if p.strip()]; chunks=[]; current=""
        for paragraph in paragraphs:
            if current and len(current)+len(paragraph)+2>self.max_chars: chunks.append(current); current=current[-self.overlap:]+"\n\n"+paragraph
            else: current=(current+"\n\n"+paragraph).strip()
            while len(current)>self.max_chars: chunks.append(current[:self.max_chars]); current=current[self.max_chars-self.overlap:]
        if current: chunks.append(current)
        return chunks
    def _chunks_for_section(self,section,source_text:str,heading_context:list[str])->list[str]:
        context="\n".join(x for x in heading_context if x)
        body=source_text.strip()
        if not body:
            return []
        section_type=str(section["section_type"] or "").lower()
        if section_type=="heading" and len(body)<self.min_useful_chars:
            return []
        body_chunks=self._split(body)
        if not context or section_type=="heading":
            return body_chunks
        chunks=[]
        for chunk in body_chunks:
            normalized_context=context.lower()
            text=chunk if chunk.lower().startswith(normalized_context) else f"{context}\n\n{chunk}"
            chunks.append(text)
        return chunks
    @staticmethod
    def _heading_text(section,source_text:str)->str|None:
        if str(section["section_type"] or "").lower()!="heading":
            return None
        text=source_text.strip()
        if not text:
            return None
        return text[:300]
    def _insert_chunk(self,db,section,text:str,indexes:dict[str,int],metadata_only:bool=False)->int:
        i=indexes.get(section["document_id"],0); indexes[section["document_id"]]=i+1; text_hash=hashlib.sha256(text.encode()).hexdigest(); cid=str(uuid.uuid5(uuid.UUID("a894d7f7-3ad6-46d1-b407-5bdfc0a90398"),f'{section["document_id"]}:{i}:{text_hash}'))
        version=self.fingerprint(metadata_only)
        db.execute("INSERT INTO chunks(chunk_id,document_id,section_id,chunk_index,text,text_hash,filename,relative_path,extension,page_number,sheet_name,row_start,row_end,confidence,chunker_version,processing_level,privacy_level,progressive_state,sensitivity,source_item_id,source_location,ocr_provider,ocr_quality_score,ocr_state) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",(cid,section["document_id"],section["section_id"],i,text,text_hash,section["filename"],section["relative_path"],section["extension"],section["page_number"],section["sheet_name"],section["row_start"],section["row_end"],section["confidence"],version,section["processing_level"],section["privacy_level"],section["progressive_state"],section["sensitivity"],section["source_item_id"],section["source_location"],section["ocr_provider"],section["ocr_quality_score"],section["ocr_state"])); db.execute("INSERT INTO chunks_fts(chunk_id,text,filename,relative_path) VALUES(?,?,?,?)",(cid,text,section["filename"],section["relative_path"])); return 1
    @staticmethod
    def _trusted_ocr(section)->bool:
        if section["user_verified_transcription"]: return True
        return section["ocr_state"] in ("HIGH_CONFIDENCE","MEDIUM_CONFIDENCE")
    def run(self,document_ids:set[str]|None=None)->int:
        created=0
        with self.metadata.connect() as db:
            params=[]
            conditions=["src.processing_level='FULL_INDEX'"]
            if document_ids:
                conditions.append(f"s.document_id IN ({','.join('?' for _ in document_ids)})")
                params=list(document_ids)
            filter_sql="WHERE "+" AND ".join(conditions)
            sections=db.execute(f"""SELECT s.*,src.filename,src.relative_path,src.extension,src.processing_level,src.privacy_level,src.progressive_state,src.sensitivity,src.source_item_id,src.source_location FROM document_sections s JOIN document_sources src ON src.source_id=(SELECT source_id FROM document_sources WHERE document_id=s.document_id AND availability_status='AVAILABLE' ORDER BY absolute_path LIMIT 1) {filter_sql} ORDER BY s.document_id,s.section_index""",params).fetchall()
            documents={r["document_id"] for r in sections};
            for did in documents:
                db.execute("DELETE FROM embeddings WHERE chunk_id IN (SELECT chunk_id FROM chunks WHERE document_id=?)",(did,))
                db.execute("DELETE FROM chunks_fts WHERE chunk_id IN (SELECT chunk_id FROM chunks WHERE document_id=?)",(did,))
                db.execute("DELETE FROM chunks WHERE document_id=?",(did,))
            indexes={}
            metadata_added=set()
            heading_context_by_document={}
            for section in sections:
                is_ocr=str(section["extraction_method"]).startswith("OCR")
                if is_ocr and not self._trusted_ocr(section):
                    db.execute("UPDATE documents SET progressive_state=? WHERE document_id=?",(section["ocr_state"] or "NEEDS_REVIEW",section["document_id"]))
                    db.execute("UPDATE document_sources SET progressive_state=? WHERE document_id=?",(section["ocr_state"] or "NEEDS_REVIEW",section["document_id"]))
                    db.execute("UPDATE source_items SET progressive_state=? WHERE document_id=?",(section["ocr_state"] or "NEEDS_REVIEW",section["document_id"]))
                    continue
                source_text=section["user_verified_transcription"] if section["user_verified_transcription"] else section["cleaned_text"]
                document_id=section["document_id"]
                heading_context=heading_context_by_document.setdefault(document_id,[])
                heading=self._heading_text(section,source_text)
                if heading:
                    heading_context[:] = (heading_context + [heading])[-3:]
                for text in self._chunks_for_section(section,source_text,heading_context): created+=self._insert_chunk(db,section,text,indexes)
        return created
