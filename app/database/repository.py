from __future__ import annotations
import sqlite3
import json
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Sequence
from app.models import FileInventory, ScanMetrics

SCHEMA_VERSION=9
ID_NAMESPACE=uuid.UUID("90f69ee3-6b15-4d04-95d6-7b53963c9f8d")
class MetadataRepository:
    def __init__(self,database_path:Path)->None:
        self.database_path=database_path; database_path.parent.mkdir(parents=True,exist_ok=True)
    @contextmanager
    def connect(self)->Iterator[sqlite3.Connection]:
        db=sqlite3.connect(self.database_path,timeout=30); db.row_factory=sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON"); db.execute("PRAGMA journal_mode=WAL"); db.execute("PRAGMA synchronous=NORMAL")
        try: yield db; db.commit()
        except Exception: db.rollback(); raise
        finally: db.close()
    @staticmethod
    def _exists(db:sqlite3.Connection,name:str)->bool:
        return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone() is not None
    def initialize(self)->None:
        with self.connect() as db:
            version=db.execute("SELECT COALESCE(MAX(version),0) FROM schema_migrations").fetchone()[0] if self._exists(db,"schema_migrations") else 0
            if version==1: self._migrate_v1(db)
            self._create_v2(db); self._upgrade_v3(db); self._upgrade_v4(db); self._upgrade_v5(db); self._upgrade_v6(db); self._upgrade_v7(db); self._upgrade_v8(db); self._upgrade_v9(db); self._repair_outlook_parent_external_ids(db); self._reconcile_all_scope_statuses(db); db.execute("INSERT OR IGNORE INTO schema_migrations(version) VALUES(?)",(SCHEMA_VERSION,))
    @staticmethod
    def _upgrade_v3(db:sqlite3.Connection)->None:
        columns={r[1] for r in db.execute("PRAGMA table_info(document_sources)")}
        if "relative_path" not in columns: db.execute("ALTER TABLE document_sources ADD COLUMN relative_path TEXT NOT NULL DEFAULT ''")
        if "parent_folder" not in columns: db.execute("ALTER TABLE document_sources ADD COLUMN parent_folder TEXT NOT NULL DEFAULT ''")
        columns={r[1] for r in db.execute("PRAGMA table_info(documents)")}
        if "availability_status" not in columns: db.execute("ALTER TABLE documents ADD COLUMN availability_status TEXT NOT NULL DEFAULT 'AVAILABLE'")
    @staticmethod
    def _upgrade_v4(db:sqlite3.Connection)->None:
        db.executescript("""
CREATE TABLE IF NOT EXISTS connectors(connector_id TEXT PRIMARY KEY,connector_type TEXT NOT NULL,display_name TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'DISCONNECTED',created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS connector_accounts(account_id TEXT PRIMARY KEY,connector_id TEXT NOT NULL REFERENCES connectors(connector_id),account_identifier TEXT NOT NULL,auth_status TEXT NOT NULL DEFAULT 'UNKNOWN',credential_ref TEXT,scope_json TEXT NOT NULL DEFAULT '{}',sync_cursor TEXT,status TEXT NOT NULL DEFAULT 'ACTIVE',last_sync_at TEXT,error TEXT,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS sync_runs(sync_run_id INTEGER PRIMARY KEY AUTOINCREMENT,connector_id TEXT NOT NULL REFERENCES connectors(connector_id),account_id TEXT,started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,finished_at TEXT,status TEXT NOT NULL DEFAULT 'RUNNING',cursor_before TEXT,cursor_after TEXT,items_listed INTEGER NOT NULL DEFAULT 0,items_new INTEGER NOT NULL DEFAULT 0,items_modified INTEGER NOT NULL DEFAULT 0,items_deleted INTEGER NOT NULL DEFAULT 0,bytes_downloaded INTEGER NOT NULL DEFAULT 0,attachments_found INTEGER NOT NULL DEFAULT 0,messages_found INTEGER NOT NULL DEFAULT 0,documents_canonicalized INTEGER NOT NULL DEFAULT 0,duplicates_found INTEGER NOT NULL DEFAULT 0,parse_jobs_created INTEGER NOT NULL DEFAULT 0,failures INTEGER NOT NULL DEFAULT 0,error TEXT);
CREATE TABLE IF NOT EXISTS source_items(source_item_id TEXT PRIMARY KEY,connector_id TEXT NOT NULL REFERENCES connectors(connector_id),connector_type TEXT NOT NULL,external_id TEXT NOT NULL,parent_external_id TEXT,display_name TEXT NOT NULL,original_filename TEXT,mime_type TEXT,extension TEXT NOT NULL DEFAULT '',size_bytes INTEGER,created_at_source TEXT,modified_at_source TEXT,content_hash TEXT,etag TEXT,source_location TEXT,relative_path TEXT,web_url TEXT,is_folder INTEGER NOT NULL DEFAULT 0,is_deleted INTEGER NOT NULL DEFAULT 0,metadata_json TEXT NOT NULL DEFAULT '{}',document_id TEXT REFERENCES documents(document_id),source_id TEXT REFERENCES document_sources(source_id),cache_path TEXT,first_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,last_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,UNIQUE(connector_id,external_id));
CREATE TABLE IF NOT EXISTS source_changes(change_id INTEGER PRIMARY KEY AUTOINCREMENT,source_item_id TEXT NOT NULL,connector_id TEXT NOT NULL,change_type TEXT NOT NULL,old_hash TEXT,new_hash TEXT,details_json TEXT NOT NULL DEFAULT '{}',created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE INDEX IF NOT EXISTS idx_source_items_connector ON source_items(connector_id,external_id);
CREATE INDEX IF NOT EXISTS idx_source_items_document ON source_items(document_id);
CREATE INDEX IF NOT EXISTS idx_source_items_hash ON source_items(content_hash);
""")
        columns={r[1] for r in db.execute("PRAGMA table_info(document_sources)")}
        for name,kind in {"source_item_id":"TEXT","connector_type":"TEXT NOT NULL DEFAULT 'local'","source_location":"TEXT","web_url":"TEXT","metadata_json":"TEXT NOT NULL DEFAULT '{}'","cache_path":"TEXT"}.items():
            if name not in columns: db.execute(f"ALTER TABLE document_sources ADD COLUMN {name} {kind}")
    @staticmethod
    def _upgrade_v5(db:sqlite3.Connection)->None:
        for table in ("source_items","document_sources","documents","chunks"):
            if not MetadataRepository._exists(db,table): continue
            columns={r[1] for r in db.execute(f"PRAGMA table_info({table})")}
            additions={}
            if table in {"source_items","document_sources","documents","chunks"}:
                additions.update({"processing_level":"TEXT NOT NULL DEFAULT 'FULL_INDEX'","privacy_level":"TEXT NOT NULL DEFAULT 'LOCAL_ONLY'","progressive_state":"TEXT NOT NULL DEFAULT 'DISCOVERED'","sensitivity":"TEXT NOT NULL DEFAULT 'unknown'"})
            if table in {"source_items","document_sources"}:
                additions.update({"policy_reason":"TEXT","matched_policy_rule":"TEXT"})
            for name,kind in additions.items():
                if name not in columns: db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
        db.executescript("""
CREATE TABLE IF NOT EXISTS ingestion_policies(policy_id TEXT PRIMARY KEY,scope_type TEXT NOT NULL,scope_value TEXT NOT NULL,processing_level TEXT NOT NULL,privacy_level TEXT NOT NULL,rule_json TEXT NOT NULL DEFAULT '{}',priority INTEGER NOT NULL DEFAULT 100,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE VIRTUAL TABLE IF NOT EXISTS source_items_fts USING fts5(source_item_id UNINDEXED,display_name,original_filename,relative_path,source_location,mime_type,metadata);
""")
    @staticmethod
    def _upgrade_v6(db:sqlite3.Connection)->None:
        for table in ("source_items","document_sources"):
            if not MetadataRepository._exists(db,table): continue
            columns={r[1] for r in db.execute(f"PRAGMA table_info({table})")}
            if "scope_status" not in columns: db.execute(f"ALTER TABLE {table} ADD COLUMN scope_status TEXT NOT NULL DEFAULT 'ACTIVE_SCOPE'")
    @staticmethod
    def _upgrade_v7(db:sqlite3.Connection)->None:
        if not MetadataRepository._exists(db,"connector_accounts"): return
        columns={r[1] for r in db.execute("PRAGMA table_info(connector_accounts)")}
        for name,kind in {"email_address":"TEXT","display_name":"TEXT","connected_at":"TEXT"}.items():
            if name not in columns: db.execute(f"ALTER TABLE connector_accounts ADD COLUMN {name} {kind}")
    @staticmethod
    def _upgrade_v8(db:sqlite3.Connection)->None:
        db.executescript("""
CREATE TABLE IF NOT EXISTS gmail_access_policies(account_id TEXT PRIMARY KEY REFERENCES connector_accounts(account_id),selected_categories TEXT NOT NULL DEFAULT '[]',selected_custom_label_ids TEXT NOT NULL DEFAULT '[]',content_access_mode TEXT NOT NULL DEFAULT 'metadata_only',date_from TEXT,date_to TEXT,exclude_spam INTEGER NOT NULL DEFAULT 1,exclude_trash INTEGER NOT NULL DEFAULT 1,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
""")
    @staticmethod
    def _upgrade_v9(db:sqlite3.Connection)->None:
        for table in ("source_items","document_sources"):
            if not MetadataRepository._exists(db,table): continue
            columns={r[1] for r in db.execute(f"PRAGMA table_info({table})")}
            additions={
                "storage_mode":"TEXT",
                "cache_state":"TEXT NOT NULL DEFAULT 'NOT_MATERIALIZED'",
                "cache_bytes":"INTEGER NOT NULL DEFAULT 0",
                "cache_released_at":"TEXT",
                "cache_error":"TEXT",
            }
            for name,kind in additions.items():
                if name not in columns: db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
            if table=="source_items":
                db.execute("UPDATE source_items SET storage_mode=COALESCE(storage_mode,CASE WHEN connector_type='local' THEN 'KEEP_IN_PLACE' ELSE 'PROCESS_AND_RELEASE' END)")
            else:
                db.execute("UPDATE document_sources SET storage_mode=COALESCE(storage_mode,CASE WHEN connector_type='local' THEN 'KEEP_IN_PLACE' ELSE 'PROCESS_AND_RELEASE' END)")
    @staticmethod
    def _repair_outlook_parent_external_ids(db:sqlite3.Connection)->None:
        if not MetadataRepository._exists(db,"source_items"):
            return
        db.execute("""UPDATE source_items
            SET parent_external_id='message:' || parent_external_id
            WHERE connector_type='outlook'
              AND parent_external_id IS NOT NULL
              AND parent_external_id<>''
              AND parent_external_id NOT LIKE 'message:%'""")
        if MetadataRepository._exists(db,"document_sources"):
            db.execute("""UPDATE document_sources
                SET parent_folder='message:' || parent_folder
                WHERE connector_type='outlook'
                  AND parent_folder IS NOT NULL
                  AND parent_folder<>''
                  AND parent_folder NOT LIKE 'message:%'""")
    def _migrate_v1(self,db:sqlite3.Connection)->None:
        for table in ("documents","document_sources","processing_runs","errors"):
            if self._exists(db,table) and not self._exists(db,"legacy_v1_"+table): db.execute(f"ALTER TABLE {table} RENAME TO legacy_v1_{table}")
        self._create_v2(db)
        db.execute("INSERT OR IGNORE INTO documents(document_id,canonical_hash,size_bytes,document_status,created_at,updated_at) SELECT document_id,content_hash,size_bytes,UPPER(processing_status),created_at,updated_at FROM legacy_v1_documents")
        db.execute("INSERT OR IGNORE INTO roots(root_id,absolute_path) SELECT lower(hex(randomblob(16))),root_path FROM legacy_v1_document_sources GROUP BY root_path")
        db.execute("""INSERT OR IGNORE INTO document_sources(source_id,document_id,root_id,absolute_path,filename,extension,size_bytes,modified_time,created_time,availability_status,support_status,change_status,first_seen,last_seen)
          SELECT s.source_id,s.document_id,r.root_id,s.full_path,s.filename,s.extension,s.size_bytes,s.modified_time,s.created_time,CASE s.is_present WHEN 1 THEN 'AVAILABLE' ELSE 'MISSING' END,'SUPPORTED','MIGRATED',s.updated_at,s.updated_at FROM legacy_v1_document_sources s JOIN roots r ON r.absolute_path=s.root_path""")
    @staticmethod
    def _create_v2(db:sqlite3.Connection)->None:
        db.executescript("""
CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY,applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS roots(root_id TEXT PRIMARY KEY,absolute_path TEXT NOT NULL UNIQUE,storage_hint TEXT NOT NULL DEFAULT 'unknown',created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS documents(document_id TEXT PRIMARY KEY,canonical_hash TEXT UNIQUE,size_bytes INTEGER NOT NULL,document_status TEXT NOT NULL DEFAULT 'DISCOVERED',partial_fingerprint TEXT,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS scans(scan_id INTEGER PRIMARY KEY AUTOINCREMENT,root_id TEXT NOT NULL REFERENCES roots(root_id),status TEXT NOT NULL DEFAULT 'RUNNING',started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,finished_at TEXT,files_seen INTEGER NOT NULL DEFAULT 0,bytes_seen INTEGER NOT NULL DEFAULT 0,supported_files INTEGER NOT NULL DEFAULT 0,deferred_files INTEGER NOT NULL DEFAULT 0,unsupported_files INTEGER NOT NULL DEFAULT 0,new_files INTEGER NOT NULL DEFAULT 0,modified_files INTEGER NOT NULL DEFAULT 0,unchanged_files INTEGER NOT NULL DEFAULT 0,missing_files INTEGER NOT NULL DEFAULT 0,duplicate_candidates INTEGER NOT NULL DEFAULT 0,confirmed_duplicates INTEGER NOT NULL DEFAULT 0,partial_hash_files INTEGER NOT NULL DEFAULT 0,partial_hash_bytes INTEGER NOT NULL DEFAULT 0,full_hash_files INTEGER NOT NULL DEFAULT 0,full_hash_bytes INTEGER NOT NULL DEFAULT 0,traversal_seconds REAL NOT NULL DEFAULT 0,metadata_seconds REAL NOT NULL DEFAULT 0,database_seconds REAL NOT NULL DEFAULT 0,hashing_seconds REAL NOT NULL DEFAULT 0,total_seconds REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS document_sources(source_id TEXT PRIMARY KEY,document_id TEXT REFERENCES documents(document_id),root_id TEXT NOT NULL REFERENCES roots(root_id),absolute_path TEXT NOT NULL UNIQUE,filename TEXT NOT NULL,extension TEXT NOT NULL,size_bytes INTEGER NOT NULL,modified_time REAL NOT NULL,created_time REAL,availability_status TEXT NOT NULL DEFAULT 'AVAILABLE',support_status TEXT NOT NULL,change_status TEXT NOT NULL,partial_fingerprint TEXT,canonical_hash TEXT,first_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,last_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,last_seen_scan_id INTEGER REFERENCES scans(scan_id));
CREATE TABLE IF NOT EXISTS processing_jobs(job_id INTEGER PRIMARY KEY AUTOINCREMENT,document_id TEXT REFERENCES documents(document_id),source_id TEXT REFERENCES document_sources(source_id),job_type TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'PENDING',priority INTEGER NOT NULL DEFAULT 100,attempt_count INTEGER NOT NULL DEFAULT 0,last_error TEXT,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,UNIQUE(document_id,job_type));
CREATE TABLE IF NOT EXISTS processing_errors(error_id INTEGER PRIMARY KEY AUTOINCREMENT,scan_id INTEGER REFERENCES scans(scan_id),source_path TEXT NOT NULL,stage TEXT NOT NULL,error_type TEXT NOT NULL,message TEXT NOT NULL,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_sources_root_seen ON document_sources(root_id,last_seen_scan_id); CREATE INDEX IF NOT EXISTS idx_sources_size ON document_sources(size_bytes); CREATE INDEX IF NOT EXISTS idx_sources_document ON document_sources(document_id); CREATE INDEX IF NOT EXISTS idx_sources_partial ON document_sources(partial_fingerprint); CREATE INDEX IF NOT EXISTS idx_jobs_status ON processing_jobs(status,priority);
""")
    def begin_scan(self,root_id:str,root_path:str,storage_hint:str="unknown")->int:
        with self.connect() as db:
            db.execute("INSERT OR IGNORE INTO roots(root_id,absolute_path,storage_hint) VALUES(?,?,?)",(root_id,root_path,storage_hint))
            db.execute("UPDATE roots SET storage_hint=? WHERE root_id=? AND storage_hint='REMOVED_FROM_APP'",(storage_hint,root_id))
            db.execute("UPDATE document_sources SET scope_status='ACTIVE_SCOPE' WHERE root_id=? AND scope_status='OUT_OF_SCOPE'",(root_id,))
            db.execute("UPDATE scans SET status='INTERRUPTED',finished_at=CURRENT_TIMESTAMP WHERE root_id=? AND status='RUNNING'",(root_id,))
            return int(db.execute("INSERT INTO scans(root_id) VALUES(?)",(root_id,)).lastrowid)
    def existing_sources(self,root_id:str)->dict[str,sqlite3.Row]:
        with self.connect() as db:
            rows=db.execute("SELECT source_id,absolute_path,document_id,size_bytes,modified_time,partial_fingerprint,canonical_hash FROM document_sources WHERE root_id=?",(root_id,)).fetchall()
            import os
            return {os.path.normcase(str(r["absolute_path"])):r for r in rows}
    def persist_inventory(self,items:Sequence[FileInventory],root_id:str,scan_id:int,root_path:str)->None:
        with self.connect() as db:
            db.executemany("INSERT OR IGNORE INTO documents(document_id,size_bytes) VALUES(?,?)",[(x.document_id,x.size_bytes) for x in items])
            db.executemany("""INSERT INTO document_sources(source_id,document_id,root_id,absolute_path,filename,extension,size_bytes,modified_time,created_time,availability_status,support_status,change_status,last_seen_scan_id,relative_path,parent_folder,source_location,metadata_json,storage_mode)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'KEEP_IN_PLACE')
                ON CONFLICT(absolute_path) DO UPDATE SET filename=excluded.filename,extension=excluded.extension,size_bytes=excluded.size_bytes,modified_time=excluded.modified_time,created_time=excluded.created_time,availability_status=excluded.availability_status,support_status=excluded.support_status,change_status=excluded.change_status,relative_path=excluded.relative_path,parent_folder=excluded.parent_folder,source_location=excluded.source_location,metadata_json=excluded.metadata_json,storage_mode='KEEP_IN_PLACE',scope_status='ACTIVE_SCOPE',partial_fingerprint=CASE WHEN excluded.change_status='MODIFIED' OR excluded.availability_status<>'AVAILABLE' THEN NULL ELSE document_sources.partial_fingerprint END,canonical_hash=CASE WHEN excluded.change_status='MODIFIED' OR excluded.availability_status<>'AVAILABLE' THEN NULL ELSE document_sources.canonical_hash END,last_seen=CURRENT_TIMESTAMP,last_seen_scan_id=excluded.last_seen_scan_id""",[(x.source_id,x.document_id,root_id,str(x.absolute_path),x.filename,x.extension,x.size_bytes,x.modified_time,x.created_time,x.availability_status,x.support_status,x.change_status,scan_id,str(x.absolute_path.relative_to(Path(root_path))),x.absolute_path.parent.name,x.source_location,json.dumps(x.metadata)) for x in items])
    def duplicate_size_candidates(self,scan_id:int)->list[sqlite3.Row]:
        """Use indexed sizes to fetch only global candidates affected by this scan."""
        with self.connect() as db: return db.execute("""SELECT * FROM document_sources WHERE availability_status='AVAILABLE' AND size_bytes IN (SELECT size_bytes FROM document_sources WHERE last_seen_scan_id=? AND change_status IN ('NEW','MODIFIED') GROUP BY size_bytes) AND size_bytes IN (SELECT size_bytes FROM document_sources WHERE availability_status='AVAILABLE' GROUP BY size_bytes HAVING COUNT(*)>1) ORDER BY size_bytes""",(scan_id,)).fetchall()
    def save_fingerprints(self,partials:Sequence[tuple[str,str]],fulls:Sequence[tuple[str,str]])->None:
        with self.connect() as db:
            db.executemany("UPDATE document_sources SET partial_fingerprint=? WHERE source_id=?",[(h,s) for s,h in partials]); db.executemany("UPDATE document_sources SET canonical_hash=? WHERE source_id=?",[(h,s) for s,h in fulls])
    def sources_missing_hash_by_size(self,size_bytes:int)->list[sqlite3.Row]:
        with self.connect() as db:
            return db.execute("SELECT source_id,absolute_path,size_bytes FROM document_sources WHERE availability_status='AVAILABLE' AND size_bytes=? AND canonical_hash IS NULL",(size_bytes,)).fetchall()
    def resolve_documents_and_jobs(self,root_id:str)->tuple[int,int]:
        import uuid
        with self.connect() as db:
            rows=db.execute("SELECT source_id,document_id,size_bytes,partial_fingerprint,canonical_hash,support_status,processing_level FROM document_sources WHERE availability_status='AVAILABLE'").fetchall(); pc={}; hc={}
            for r in rows:
                if r["partial_fingerprint"]: pc[r["partial_fingerprint"]]=pc.get(r["partial_fingerprint"],0)+1
                if r["canonical_hash"]: hc[r["canonical_hash"]]=hc.get(r["canonical_hash"],0)+1
            for r in rows:
                did=r["document_id"]
                if r["canonical_hash"]:
                    previous_did=did; did=str(uuid.uuid5(uuid.UUID("90f69ee3-6b15-4d04-95d6-7b53963c9f8d"),r["canonical_hash"])); status="DUPLICATE_CONFIRMED" if hc[r["canonical_hash"]]>1 else "DISCOVERED"
                    db.execute("INSERT OR IGNORE INTO documents(document_id,canonical_hash,size_bytes,document_status,partial_fingerprint) VALUES(?,?,?,?,?)",(did,r["canonical_hash"],r["size_bytes"],status,r["partial_fingerprint"])); db.execute("UPDATE document_sources SET document_id=? WHERE source_id=?",(did,r["source_id"]))
                    if previous_did!=did: db.execute("UPDATE processing_jobs SET status='CANCELLED',updated_at=CURRENT_TIMESTAMP WHERE document_id=? AND status='PENDING'",(previous_did,))
                elif r["partial_fingerprint"] and pc[r["partial_fingerprint"]]>1: db.execute("UPDATE documents SET document_status='DUPLICATE_CANDIDATE',partial_fingerprint=? WHERE document_id=?",(r["partial_fingerprint"],did))
                if r["support_status"]=="SUPPORTED" and r["processing_level"] in ("EXTRACT_TEXT","FULL_INDEX"): db.execute("INSERT OR IGNORE INTO processing_jobs(document_id,source_id,job_type) VALUES(?,?,'PARSE')",(did,r["source_id"]))
            return sum(c for c in pc.values() if c>1),sum(c-1 for c in hc.values() if c>1)
    def finish_scan(self,m:ScanMetrics)->None:
        with self.connect() as db:
            rid=db.execute("SELECT root_id FROM scans WHERE scan_id=?",(m.scan_id,)).fetchone()[0]; m.missing_files=db.execute("UPDATE document_sources SET availability_status='MISSING',change_status='MISSING' WHERE root_id=? AND availability_status IN ('AVAILABLE','ONLINE_ONLY','HYDRATING','WAITING_FOR_DOWNLOAD','ERROR') AND (last_seen_scan_id IS NULL OR last_seen_scan_id<>?)",(rid,m.scan_id)).rowcount
            db.execute("UPDATE documents SET availability_status=CASE WHEN EXISTS(SELECT 1 FROM document_sources s WHERE s.document_id=documents.document_id AND s.availability_status='AVAILABLE') THEN 'AVAILABLE' ELSE 'MISSING' END")
            fields=["files_seen","bytes_seen","supported_files","deferred_files","unsupported_files","new_files","modified_files","unchanged_files","missing_files","duplicate_candidates","confirmed_duplicates","partial_hash_files","partial_hash_bytes","full_hash_files","full_hash_bytes","traversal_seconds","metadata_seconds","database_seconds","hashing_seconds","total_seconds"]
            db.execute(f"UPDATE scans SET status='COMPLETE',finished_at=CURRENT_TIMESTAMP,{','.join(x+'=?' for x in fields)} WHERE scan_id=?",tuple(getattr(m,x) for x in fields)+(m.scan_id,))
    def list_sources(self)->list[sqlite3.Row]:
        with self.connect() as db: return db.execute("SELECT s.*,d.document_status,(SELECT COUNT(*) FROM document_sources x WHERE x.document_id=s.document_id AND x.availability_status='AVAILABLE') copy_count FROM document_sources s LEFT JOIN documents d USING(document_id) ORDER BY filename,absolute_path").fetchall()
    def latest_scan(self)->sqlite3.Row|None:
        with self.connect() as db: return db.execute("SELECT s.*,r.absolute_path root_path,r.storage_hint FROM scans s JOIN roots r USING(root_id) ORDER BY scan_id DESC LIMIT 1").fetchone()
    def record_error(self,scan_id:int,path:str,error:Exception)->None:
        with self.connect() as db: db.execute("INSERT INTO processing_errors(scan_id,source_path,stage,error_type,message) VALUES(?,?,'DISCOVERY',?,?)",(scan_id,path,type(error).__name__,str(error)[:1000]))
    def ensure_connector(self,connector_id:str,connector_type:str,display_name:str,status:str="CONNECTED")->None:
        with self.connect() as db:
            db.execute("INSERT INTO connectors(connector_id,connector_type,display_name,status) VALUES(?,?,?,?) ON CONFLICT(connector_id) DO UPDATE SET connector_type=excluded.connector_type,display_name=excluded.display_name,status=excluded.status,updated_at=CURRENT_TIMESTAMP",(connector_id,connector_type,display_name,status))
    def ensure_connector_account(self,account_id:str,connector_id:str,account_identifier:str,auth_status:str="UNKNOWN",credential_ref:str|None=None,scope:dict[str,Any]|None=None)->None:
        with self.connect() as db:
            db.execute("INSERT INTO connector_accounts(account_id,connector_id,account_identifier,auth_status,credential_ref,scope_json) VALUES(?,?,?,?,?,?) ON CONFLICT(account_id) DO UPDATE SET auth_status=excluded.auth_status,credential_ref=excluded.credential_ref,scope_json=excluded.scope_json,updated_at=CURRENT_TIMESTAMP",(account_id,connector_id,account_identifier,auth_status,credential_ref,json.dumps(scope or {})))
    def update_connector_scope(self,account_id:str,scope:dict[str,Any])->None:
        with self.connect() as db:
            db.execute("UPDATE connector_accounts SET scope_json=?,updated_at=CURRENT_TIMESTAMP WHERE account_id=?",(json.dumps(scope),account_id))
            row=db.execute("SELECT connector_id FROM connector_accounts WHERE account_id=?",(account_id,)).fetchone()
            if row:
                self._reconcile_scope_status(db,row["connector_id"],scope)
    @staticmethod
    def _reconcile_scope_status(db:sqlite3.Connection,connector_id:str,scope:dict[str,Any])->None:
        connector = db.execute("SELECT connector_type FROM connectors WHERE connector_id=?",(connector_id,)).fetchone()
        connector_type = connector["connector_type"] if connector else ""
        if connector_type in {"gmail","outlook"}:
            db.execute("UPDATE source_items SET scope_status=CASE WHEN is_deleted=1 THEN 'UNAVAILABLE' ELSE 'ACTIVE_SCOPE' END WHERE connector_id=?",(connector_id,))
            db.execute("""UPDATE document_sources SET scope_status=COALESCE((SELECT scope_status FROM source_items WHERE source_items.source_item_id=document_sources.source_item_id),'ACTIVE_SCOPE')
                WHERE source_item_id IN (SELECT source_item_id FROM source_items WHERE connector_id=?)""",(connector_id,))
            return
        file_ids=set(scope.get("file_ids") or [])
        folder_ids=set(scope.get("folder_ids") or [])
        selected_items=scope.get("selected_items") or []
        folder_paths={str(item.get("path_lower") or "").rstrip("/").lower() for item in selected_items if isinstance(item,dict) and str(item.get("type") or "").upper()=="FOLDER" and item.get("path_lower")}
        file_paths={str(item.get("path_lower") or "").rstrip("/").lower() for item in selected_items if isinstance(item,dict) and str(item.get("type") or "").upper()=="FILE" and item.get("path_lower")}
        active_ids=file_ids | folder_ids
        db.execute("UPDATE source_items SET scope_status='OUT_OF_SCOPE' WHERE connector_id=?",(connector_id,))
        if active_ids or folder_ids:
            db.execute(f"""UPDATE source_items SET scope_status='ACTIVE_SCOPE'
                WHERE connector_id=? AND (external_id IN ({','.join('?' for _ in active_ids) or "NULL"}) OR parent_external_id IN ({','.join('?' for _ in folder_ids) or "NULL"}))""",(connector_id,*active_ids,*folder_ids))
        for path in file_paths:
            db.execute("UPDATE source_items SET scope_status='ACTIVE_SCOPE' WHERE connector_id=? AND lower(source_location)=?",(connector_id,f"dropbox://{path}"))
        for path in folder_paths:
            db.execute("""UPDATE source_items SET scope_status='ACTIVE_SCOPE'
                WHERE connector_id=? AND (lower(source_location)=? OR lower(source_location) LIKE ?)""",(connector_id,f"dropbox://{path}",f"dropbox://{path}/%"))
        db.execute("UPDATE source_items SET scope_status='UNAVAILABLE' WHERE connector_id=? AND is_deleted=1",(connector_id,))
        db.execute("""UPDATE document_sources SET scope_status=COALESCE((SELECT scope_status FROM source_items WHERE source_items.source_item_id=document_sources.source_item_id),'ACTIVE_SCOPE')
            WHERE source_item_id IN (SELECT source_item_id FROM source_items WHERE connector_id=?)""",(connector_id,))
    @staticmethod
    def _reconcile_all_scope_statuses(db:sqlite3.Connection)->None:
        if not MetadataRepository._exists(db,"connector_accounts") or not MetadataRepository._exists(db,"source_items"):
            return
        for row in db.execute("SELECT connector_id,scope_json FROM connector_accounts").fetchall():
            try:
                scope=json.loads(row["scope_json"] or "{}")
            except json.JSONDecodeError:
                scope={}
            MetadataRepository._reconcile_scope_status(db,row["connector_id"],scope)
    def connector_account(self,account_id:str)->sqlite3.Row|None:
        with self.connect() as db:
            return db.execute("SELECT * FROM connector_accounts WHERE account_id=?",(account_id,)).fetchone()
    def connector_cursor(self,connector_id:str,account_id:str|None=None)->str|None:
        with self.connect() as db:
            if account_id:
                row=db.execute("SELECT sync_cursor FROM connector_accounts WHERE account_id=?",(account_id,)).fetchone()
                return None if row is None else row["sync_cursor"]
            row=db.execute("SELECT cursor_after FROM sync_runs WHERE connector_id=? AND status='COMPLETE' ORDER BY sync_run_id DESC LIMIT 1",(connector_id,)).fetchone()
            return None if row is None else row["cursor_after"]
    def begin_sync_run(self,connector_id:str,account_id:str|None=None,cursor_before:str|None=None)->int:
        with self.connect() as db:
            return int(db.execute("INSERT INTO sync_runs(connector_id,account_id,cursor_before) VALUES(?,?,?)",(connector_id,account_id,cursor_before)).lastrowid)
    def finish_sync_run(self,sync_run_id:int,status:str="COMPLETE",cursor_after:str|None=None,error:str|None=None,metrics:dict[str,int]|None=None)->None:
        metrics=metrics or {}
        fields=("items_listed","items_new","items_modified","items_deleted","bytes_downloaded","attachments_found","messages_found","documents_canonicalized","duplicates_found","parse_jobs_created","failures")
        with self.connect() as db:
            db.execute(f"UPDATE sync_runs SET status=?,finished_at=CURRENT_TIMESTAMP,cursor_after=?,error=?,{','.join(x+'=?' for x in fields)} WHERE sync_run_id=?",(status,cursor_after,error,*[int(metrics.get(x,0)) for x in fields],sync_run_id))
            row=db.execute("SELECT account_id FROM sync_runs WHERE sync_run_id=?",(sync_run_id,)).fetchone()
            if row and row["account_id"]:
                db.execute("UPDATE connector_accounts SET last_sync_at=CURRENT_TIMESTAMP,sync_cursor=?,status=?,error=?,updated_at=CURRENT_TIMESTAMP WHERE account_id=?",(cursor_after,status,error,row["account_id"]))
    def connector_item_row(self,connector_id:str,external_id:str)->sqlite3.Row|None:
        with self.connect() as db:
            return db.execute("SELECT * FROM source_items WHERE connector_id=? AND external_id=?",(connector_id,external_id)).fetchone()
    def persist_connector_source(self,item:Any,cache_path:Path|None,content_hash:str|None,support_status:str,sync_run_id:int|None=None,decision:Any|None=None)->tuple[str|None,str|None,str]:
        import uuid
        old=self.connector_item_row(item.connector_id,item.external_id)
        old_doc=old["document_id"] if old else None
        old_hash=old["content_hash"] if old else None
        change="DELETED" if item.is_deleted else ("NEW" if old is None else ("MODIFIED" if (content_hash and old_hash and content_hash!=old_hash) or (item.etag and old["etag"] and item.etag!=old["etag"]) else "UNCHANGED"))
        processing_level=getattr(getattr(decision,"processing_level",None),"value",getattr(decision,"processing_level","FULL_INDEX"))
        privacy_level=getattr(getattr(decision,"privacy_level",None),"value",getattr(decision,"privacy_level","LOCAL_ONLY"))
        progressive_state=getattr(getattr(decision,"progressive_state",None),"value",getattr(decision,"progressive_state","DISCOVERED"))
        sensitivity=getattr(decision,"sensitivity","unknown")
        policy_reason=getattr(decision,"reason",None)
        matched_policy_rule=getattr(decision,"matched_rule",None)
        source_id=str(uuid.uuid5(ID_NAMESPACE,f"source-item:{item.connector_id}:{item.external_id}"))
        document_id=None if item.is_deleted or item.is_folder or privacy_level=="DO_NOT_PROCESS" or processing_level=="IGNORE" else (str(uuid.uuid5(ID_NAMESPACE,content_hash)) if content_hash else str(uuid.uuid5(ID_NAMESPACE,f"source-item:{item.source_item_id}")))
        root_id=str(uuid.uuid5(ID_NAMESPACE,f"connector-root:{item.connector_id}"))
        source_path=str(cache_path) if cache_path else (item.source_location or item.source_item_id)
        size=int(item.size_bytes or (cache_path.stat().st_size if cache_path and cache_path.exists() else 0))
        modified=item.modified_at.timestamp() if item.modified_at else 0.0
        created=item.created_at.timestamp() if item.created_at else None
        metadata=json.dumps(item.metadata,ensure_ascii=False)
        storage_mode=item.metadata.get("storage_mode") or ("KEEP_IN_PLACE" if item.connector_type=="local" else "PROCESS_AND_RELEASE")
        cache_state="MATERIALIZED" if cache_path else "NOT_MATERIALIZED"
        cache_bytes=int(cache_path.stat().st_size if cache_path and cache_path.exists() else 0)
        with self.connect() as db:
            db.execute("INSERT OR IGNORE INTO roots(root_id,absolute_path,storage_hint) VALUES(?,?,?)",(root_id,f"connector://{item.connector_id}",item.connector_type))
            db.execute("INSERT OR IGNORE INTO connectors(connector_id,connector_type,display_name,status) VALUES(?,?,?,'CONNECTED')",(item.connector_id,item.connector_type,item.connector_id))
            if document_id:
                db.execute("INSERT OR IGNORE INTO documents(document_id,canonical_hash,size_bytes,document_status,partial_fingerprint) VALUES(?,?,?,'DISCOVERED',?)",(document_id,content_hash,size,content_hash))
                if content_hash:
                    count=db.execute("SELECT COUNT(*) FROM document_sources WHERE canonical_hash=? AND availability_status='AVAILABLE'",(content_hash,)).fetchone()[0]
                    if count: db.execute("UPDATE documents SET document_status='DUPLICATE_CONFIRMED' WHERE document_id=?",(document_id,))
            db.execute("""INSERT INTO source_items(source_item_id,connector_id,connector_type,external_id,parent_external_id,display_name,original_filename,mime_type,extension,size_bytes,created_at_source,modified_at_source,content_hash,etag,source_location,relative_path,web_url,is_folder,is_deleted,metadata_json,document_id,source_id,cache_path,processing_level,privacy_level,progressive_state,sensitivity,policy_reason,matched_policy_rule)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(connector_id,external_id) DO UPDATE SET parent_external_id=excluded.parent_external_id,display_name=excluded.display_name,original_filename=excluded.original_filename,mime_type=excluded.mime_type,extension=excluded.extension,size_bytes=excluded.size_bytes,created_at_source=excluded.created_at_source,modified_at_source=excluded.modified_at_source,content_hash=excluded.content_hash,etag=excluded.etag,source_location=excluded.source_location,relative_path=excluded.relative_path,web_url=excluded.web_url,is_folder=excluded.is_folder,is_deleted=excluded.is_deleted,metadata_json=excluded.metadata_json,document_id=excluded.document_id,source_id=excluded.source_id,cache_path=excluded.cache_path,processing_level=excluded.processing_level,privacy_level=excluded.privacy_level,progressive_state=excluded.progressive_state,sensitivity=excluded.sensitivity,policy_reason=excluded.policy_reason,matched_policy_rule=excluded.matched_policy_rule,last_seen=CURRENT_TIMESTAMP""",(item.source_item_id,item.connector_id,item.connector_type,item.external_id,item.parent_external_id,item.display_name,item.original_filename,item.mime_type,item.extension,size,item.created_at.isoformat() if item.created_at else None,item.modified_at.isoformat() if item.modified_at else None,content_hash,item.etag,item.source_location,item.relative_path,item.web_url,int(item.is_folder),int(item.is_deleted),metadata,document_id,None,str(cache_path) if cache_path else None,processing_level,privacy_level,progressive_state,sensitivity,policy_reason,matched_policy_rule))
            db.execute("DELETE FROM source_items_fts WHERE source_item_id=?",(item.source_item_id,))
            db.execute("INSERT INTO source_items_fts(source_item_id,display_name,original_filename,relative_path,source_location,mime_type,metadata) VALUES(?,?,?,?,?,?,?)",(item.source_item_id,item.display_name,item.original_filename or "",item.relative_path or "",item.source_location or "",item.mime_type or "",metadata))
            if item.is_deleted:
                db.execute("UPDATE source_items SET scope_status='UNAVAILABLE' WHERE source_item_id=?",(item.source_item_id,))
                db.execute("UPDATE document_sources SET availability_status='MISSING',change_status='DELETED',last_seen=CURRENT_TIMESTAMP WHERE source_id=?",(source_id,))
            elif not item.is_folder:
                db.execute("""INSERT INTO document_sources(source_id,document_id,root_id,absolute_path,filename,extension,size_bytes,modified_time,created_time,availability_status,support_status,change_status,partial_fingerprint,canonical_hash,last_seen_scan_id,relative_path,parent_folder,source_item_id,connector_type,source_location,web_url,metadata_json,cache_path,processing_level,privacy_level,progressive_state,sensitivity,policy_reason,matched_policy_rule)
                    VALUES(?,?,?,?,?,?,?,?,?,'AVAILABLE',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(source_id) DO UPDATE SET document_id=excluded.document_id,absolute_path=excluded.absolute_path,filename=excluded.filename,extension=excluded.extension,size_bytes=excluded.size_bytes,modified_time=excluded.modified_time,created_time=excluded.created_time,availability_status='AVAILABLE',support_status=excluded.support_status,change_status=excluded.change_status,partial_fingerprint=excluded.partial_fingerprint,canonical_hash=excluded.canonical_hash,relative_path=excluded.relative_path,parent_folder=excluded.parent_folder,source_item_id=excluded.source_item_id,connector_type=excluded.connector_type,source_location=excluded.source_location,web_url=excluded.web_url,metadata_json=excluded.metadata_json,cache_path=excluded.cache_path,processing_level=excluded.processing_level,privacy_level=excluded.privacy_level,progressive_state=excluded.progressive_state,sensitivity=excluded.sensitivity,policy_reason=excluded.policy_reason,matched_policy_rule=excluded.matched_policy_rule,last_seen=CURRENT_TIMESTAMP""",(source_id,document_id,root_id,source_path,item.filename,item.extension,size,modified,created,support_status,change,content_hash,content_hash,None,item.relative_path or item.filename,item.parent_external_id or "",item.source_item_id,item.connector_type,item.source_location,item.web_url,metadata,str(cache_path) if cache_path else None,processing_level,privacy_level,progressive_state,sensitivity,policy_reason,matched_policy_rule))
                db.execute("UPDATE source_items SET source_id=? WHERE source_item_id=?",(source_id,item.source_item_id))
                db.execute("UPDATE source_items SET storage_mode=?,cache_state=?,cache_bytes=?,cache_error=NULL WHERE source_item_id=?",(storage_mode,cache_state,cache_bytes,item.source_item_id))
                db.execute("UPDATE document_sources SET storage_mode=?,cache_state=?,cache_bytes=?,cache_error=NULL WHERE source_id=?",(storage_mode,cache_state,cache_bytes,source_id))
                if support_status=="SUPPORTED" and processing_level in ("EXTRACT_TEXT","FULL_INDEX"): db.execute("INSERT OR IGNORE INTO processing_jobs(document_id,source_id,job_type) VALUES(?,?,'PARSE')",(document_id,source_id))
            if change!="UNCHANGED":
                db.execute("INSERT INTO source_changes(source_item_id,connector_id,change_type,old_hash,new_hash,details_json) VALUES(?,?,?,?,?,?)",(item.source_item_id,item.connector_id,change,old_hash,content_hash,metadata))
            if old_doc and old_doc!=document_id:
                self._invalidate_if_no_available_source(db,old_doc)
            if document_id:
                db.execute("UPDATE documents SET availability_status=CASE WHEN EXISTS(SELECT 1 FROM document_sources s WHERE s.document_id=documents.document_id AND s.availability_status='AVAILABLE') THEN 'AVAILABLE' ELSE 'MISSING' END,processing_level=?,privacy_level=?,progressive_state=?,sensitivity=?,updated_at=CURRENT_TIMESTAMP WHERE document_id=?",(processing_level,privacy_level,progressive_state,sensitivity,document_id))
        return document_id,source_id,change
    def update_cache_state(self,source_item_id:str|None=None,source_id:str|None=None,cache_state:str="NOT_MATERIALIZED",cache_path:str|None=None,cache_bytes:int=0,error:str|None=None)->None:
        with self.connect() as db:
            released=",cache_released_at=CURRENT_TIMESTAMP" if cache_state=="RELEASED" else ""
            if source_item_id:
                db.execute(f"UPDATE source_items SET cache_state=?,cache_path=?,cache_bytes=?,cache_error=?{released} WHERE source_item_id=?",(cache_state,cache_path,cache_bytes,error,source_item_id))
            if source_id:
                db.execute(f"UPDATE document_sources SET cache_state=?,cache_path=?,cache_bytes=?,cache_error=?{released} WHERE source_id=?",(cache_state,cache_path,cache_bytes,error,source_id))
    def search_source_metadata(self,query:str,limit:int=20,include_do_not_process:bool=True)->list[sqlite3.Row]:
        terms=" OR ".join(f'"{x}"' for x in query.split() if x)
        if not terms: return []
        privacy="" if include_do_not_process else "AND s.privacy_level<>'DO_NOT_PROCESS'"
        with self.connect() as db:
            return db.execute(f"""SELECT s.* FROM source_items_fts f JOIN source_items s USING(source_item_id)
                WHERE source_items_fts MATCH ? {privacy}
                ORDER BY bm25(source_items_fts) LIMIT ?""",(terms,limit)).fetchall()
    def source_item(self,source_item_id:str)->sqlite3.Row|None:
        with self.connect() as db:
            return db.execute("SELECT * FROM source_items WHERE source_item_id=?",(source_item_id,)).fetchone()
    @staticmethod
    def _invalidate_if_no_available_source(db:sqlite3.Connection,document_id:str)->None:
        available=db.execute("SELECT COUNT(*) FROM document_sources WHERE document_id=? AND availability_status='AVAILABLE'",(document_id,)).fetchone()[0]
        if available:
            return
        db.execute("UPDATE documents SET availability_status='MISSING',updated_at=CURRENT_TIMESTAMP WHERE document_id=?",(document_id,))
        for table in ("embeddings","chunks_fts","chunks","document_sections","parsed_documents"):
            if MetadataRepository._exists(db,table):
                if table=="embeddings": db.execute("DELETE FROM embeddings WHERE chunk_id IN (SELECT chunk_id FROM chunks WHERE document_id=?)",(document_id,))
                elif table=="chunks_fts": db.execute("DELETE FROM chunks_fts WHERE chunk_id IN (SELECT chunk_id FROM chunks WHERE document_id=?)",(document_id,))
                else: db.execute(f"DELETE FROM {table} WHERE document_id=?",(document_id,))
    def preferred_source(self,document_id:str)->sqlite3.Row|None:
        with self.connect() as db: return db.execute("SELECT s.*,r.absolute_path root_path FROM document_sources s JOIN roots r USING(root_id) WHERE s.document_id=? AND s.availability_status='AVAILABLE' ORDER BY CASE s.support_status WHEN 'SUPPORTED' THEN 0 ELSE 1 END,s.absolute_path LIMIT 1",(document_id,)).fetchone()
