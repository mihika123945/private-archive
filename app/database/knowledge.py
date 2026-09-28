from __future__ import annotations
import json,sqlite3
from app.database.repository import MetadataRepository
from app.parsers.base import ParsedDocument
class KnowledgeRepository:
    def __init__(self,metadata:MetadataRepository): self.metadata=metadata
    def initialize(self)->None:
        self.metadata.initialize()
        with self.metadata.connect() as db:
            db.executescript("""
CREATE TABLE IF NOT EXISTS parsed_documents(document_id TEXT PRIMARY KEY REFERENCES documents(document_id),parser_name TEXT NOT NULL,parser_version TEXT NOT NULL,content_hash TEXT,metadata_json TEXT NOT NULL DEFAULT '{}',warnings_json TEXT NOT NULL DEFAULT '[]',status TEXT NOT NULL,parse_seconds REAL NOT NULL DEFAULT 0,parsed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS document_sections(section_id INTEGER PRIMARY KEY AUTOINCREMENT,document_id TEXT NOT NULL REFERENCES documents(document_id),section_index INTEGER NOT NULL,section_type TEXT NOT NULL,page_number INTEGER,sheet_name TEXT,row_start INTEGER,row_end INTEGER,raw_text TEXT,cleaned_text TEXT NOT NULL,extraction_method TEXT NOT NULL,confidence REAL,structured_data TEXT,UNIQUE(document_id,section_index));
CREATE TABLE IF NOT EXISTS chunks(chunk_id TEXT PRIMARY KEY,document_id TEXT NOT NULL REFERENCES documents(document_id),section_id INTEGER REFERENCES document_sections(section_id),chunk_index INTEGER NOT NULL,text TEXT NOT NULL,text_hash TEXT NOT NULL,filename TEXT NOT NULL,relative_path TEXT NOT NULL,extension TEXT NOT NULL,page_number INTEGER,sheet_name TEXT,row_start INTEGER,row_end INTEGER,confidence REAL,chunker_version TEXT NOT NULL,processing_level TEXT NOT NULL DEFAULT 'FULL_INDEX',privacy_level TEXT NOT NULL DEFAULT 'LOCAL_ONLY',progressive_state TEXT NOT NULL DEFAULT 'FULLY_INDEXED',sensitivity TEXT NOT NULL DEFAULT 'unknown',source_item_id TEXT,source_location TEXT,ocr_provider TEXT,ocr_quality_score REAL,ocr_state TEXT,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS embeddings(chunk_id TEXT NOT NULL REFERENCES chunks(chunk_id),model_name TEXT NOT NULL,model_version TEXT NOT NULL,text_hash TEXT NOT NULL,dimension INTEGER NOT NULL,vector BLOB NOT NULL,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,PRIMARY KEY(chunk_id,model_name,model_version));
CREATE TABLE IF NOT EXISTS processing_metrics(metric_id INTEGER PRIMARY KEY AUTOINCREMENT,stage TEXT NOT NULL,items INTEGER NOT NULL DEFAULT 0,failures INTEGER NOT NULL DEFAULT 0,seconds REAL NOT NULL DEFAULT 0,details_json TEXT NOT NULL DEFAULT '{}',created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS ocr_attempts(attempt_id INTEGER PRIMARY KEY AUTOINCREMENT,document_id TEXT NOT NULL,section_index INTEGER,page_number INTEGER,provider TEXT NOT NULL,model_version TEXT,ocr_state TEXT,confidence REAL,quality_score REAL,chars INTEGER NOT NULL DEFAULT 0,details_json TEXT NOT NULL DEFAULT '{}',created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(chunk_id UNINDEXED,text,filename,relative_path);
""")
            columns={r[1] for r in db.execute("PRAGMA table_info(document_sections)")}
            for name,kind in {
                "ocr_provider":"TEXT",
                "ocr_model_version":"TEXT",
                "ocr_quality_score":"REAL",
                "ocr_raw_text":"TEXT",
                "ocr_cleaned_text":"TEXT",
                "ocr_fallback_history":"TEXT",
                "ocr_state":"TEXT",
                "user_verified_transcription":"TEXT",
            }.items():
                if name not in columns: db.execute(f"ALTER TABLE document_sections ADD COLUMN {name} {kind}")
            columns={r[1] for r in db.execute("PRAGMA table_info(chunks)")}
            for name,kind in {"processing_level":"TEXT NOT NULL DEFAULT 'FULL_INDEX'","privacy_level":"TEXT NOT NULL DEFAULT 'LOCAL_ONLY'","progressive_state":"TEXT NOT NULL DEFAULT 'FULLY_INDEXED'","sensitivity":"TEXT NOT NULL DEFAULT 'unknown'","source_item_id":"TEXT","source_location":"TEXT","ocr_provider":"TEXT","ocr_quality_score":"REAL","ocr_state":"TEXT"}.items():
                if name not in columns: db.execute(f"ALTER TABLE chunks ADD COLUMN {name} {kind}")
    def next_parse_jobs(self,limit:int=10,document_ids:set[str]|None=None)->list[sqlite3.Row]:
        doc_filter=""; params=[]
        if document_ids:
            doc_filter=f" AND j.document_id IN ({','.join('?' for _ in document_ids)})"
            params.extend(document_ids)
        with self.metadata.connect() as db: return db.execute(f"SELECT j.*,s.extension FROM processing_jobs j JOIN document_sources s ON s.source_id=(SELECT source_id FROM document_sources WHERE document_id=j.document_id AND availability_status='AVAILABLE' ORDER BY absolute_path LIMIT 1) WHERE j.job_type='PARSE' AND j.status='PENDING'{doc_filter} ORDER BY priority,job_id LIMIT ?",(*params,limit)).fetchall()
    def claim(self,job_id:int)->None:
        with self.metadata.connect() as db: db.execute("UPDATE processing_jobs SET status='PARSING',attempt_count=attempt_count+1,updated_at=CURRENT_TIMESTAMP WHERE job_id=?",(job_id,))
    def parsed_current(self,document_id:str,parser_version:str,content_hash:str|None,parser_name:str|None=None)->bool:
        with self.metadata.connect() as db:
            row=db.execute("SELECT parser_name,parser_version,content_hash,status FROM parsed_documents WHERE document_id=?",(document_id,)).fetchone(); return bool(row and row["parser_version"]==parser_version and (parser_name is None or row["parser_name"]==parser_name) and row["content_hash"]==content_hash and row["status"]=='PARSED')
    def save_parsed(self,result:ParsedDocument,content_hash:str|None,seconds:float)->None:
        with self.metadata.connect() as db:
            db.execute("DELETE FROM embeddings WHERE chunk_id IN (SELECT chunk_id FROM chunks WHERE document_id=?)",(result.document_id,))
            db.execute("DELETE FROM chunks_fts WHERE chunk_id IN (SELECT chunk_id FROM chunks WHERE document_id=?)",(result.document_id,))
            db.execute("DELETE FROM chunks WHERE document_id=?",(result.document_id,))
            db.execute("DELETE FROM document_sections WHERE document_id=?",(result.document_id,)); db.execute("INSERT OR REPLACE INTO parsed_documents(document_id,parser_name,parser_version,content_hash,metadata_json,warnings_json,status,parse_seconds) VALUES(?,?,?,?,?,?,'PARSED',?)",(result.document_id,result.parser_name,result.parser_version,content_hash,json.dumps(result.metadata),json.dumps(result.warnings),seconds))
            db.executemany("INSERT INTO document_sections(document_id,section_index,section_type,page_number,sheet_name,row_start,row_end,raw_text,cleaned_text,extraction_method,confidence,structured_data,ocr_provider,ocr_model_version,ocr_quality_score,ocr_raw_text,ocr_cleaned_text,ocr_fallback_history,ocr_state,user_verified_transcription) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",[(result.document_id,i,s.section_type,s.page_number,s.sheet_name,s.row_start,s.row_end,s.raw_text,s.text,s.extraction_method,s.confidence,s.structured_data,s.ocr_provider,s.ocr_model_version,s.ocr_quality_score,s.ocr_raw_text,s.ocr_cleaned_text,s.ocr_fallback_history,s.ocr_state,s.user_verified_transcription) for i,s in enumerate(result.sections)])
            attempts=[]
            for i,s in enumerate(result.sections):
                if not str(s.extraction_method).startswith("OCR"): continue
                history=[]
                if s.ocr_fallback_history:
                    try: history=json.loads(s.ocr_fallback_history)
                    except json.JSONDecodeError: history=[]
                if not history: history=[{"provider":s.ocr_provider,"version":s.ocr_model_version,"confidence":s.confidence,"quality_score":s.ocr_quality_score,"chars":len((s.ocr_raw_text or s.text or "").strip())}]
                for h in history:
                    attempts.append((result.document_id,i,s.page_number,h.get("provider") or s.ocr_provider or "unknown",h.get("version") or s.ocr_model_version,s.ocr_state,h.get("confidence"),h.get("quality_score"),int(h.get("chars") or 0),json.dumps(h,ensure_ascii=False)))
            db.executemany("INSERT INTO ocr_attempts(document_id,section_index,page_number,provider,model_version,ocr_state,confidence,quality_score,chars,details_json) VALUES(?,?,?,?,?,?,?,?,?,?)",attempts)
            db.execute("UPDATE processing_jobs SET status='PARSED',updated_at=CURRENT_TIMESTAMP WHERE document_id=? AND job_type='PARSE'",(result.document_id,)); db.execute("UPDATE documents SET document_status='PARSED',progressive_state='TEXT_EXTRACTED',updated_at=CURRENT_TIMESTAMP WHERE document_id=?",(result.document_id,)); db.execute("UPDATE document_sources SET progressive_state='TEXT_EXTRACTED' WHERE document_id=? AND processing_level IN ('EXTRACT_TEXT','FULL_INDEX')",(result.document_id,))
    def fail_job(self,job_id:int,error:Exception)->None:
        with self.metadata.connect() as db: db.execute("UPDATE processing_jobs SET status='FAILED',last_error=?,updated_at=CURRENT_TIMESTAMP WHERE job_id=?",(f"{type(error).__name__}: {error}"[:1000],job_id))
    def password_required(self,job_id:int,error:Exception)->None:
        with self.metadata.connect() as db:
            row=db.execute("SELECT document_id FROM processing_jobs WHERE job_id=?",(job_id,)).fetchone()
            message=f"{type(error).__name__}: {error}"[:1000]
            db.execute("UPDATE processing_jobs SET status='PASSWORD_REQUIRED',last_error=?,updated_at=CURRENT_TIMESTAMP WHERE job_id=?",(message,job_id))
            if row:
                db.execute("UPDATE documents SET progressive_state='PASSWORD_REQUIRED',updated_at=CURRENT_TIMESTAMP WHERE document_id=?",(row["document_id"],))
                db.execute("UPDATE document_sources SET progressive_state='PASSWORD_REQUIRED',policy_reason='This PDF is password protected.' WHERE document_id=?",(row["document_id"],))
                db.execute("UPDATE source_items SET progressive_state='PASSWORD_REQUIRED' WHERE document_id=?",(row["document_id"],))
                db.execute("DELETE FROM embeddings WHERE chunk_id IN (SELECT chunk_id FROM chunks WHERE document_id=?)",(row["document_id"],))
                db.execute("DELETE FROM chunks_fts WHERE chunk_id IN (SELECT chunk_id FROM chunks WHERE document_id=?)",(row["document_id"],))
                db.execute("DELETE FROM chunks WHERE document_id=?",(row["document_id"],))
    def sections(self)->list[sqlite3.Row]:
        with self.metadata.connect() as db: return db.execute("SELECT * FROM document_sections ORDER BY document_id,section_index").fetchall()
