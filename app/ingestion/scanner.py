from __future__ import annotations
import logging,os,time,uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from app.database import MetadataRepository
from app.deduplication import full_hash,partial_fingerprint
from app.ingestion.capabilities import support_status
from app.ingestion.file_availability import AVAILABLE_LOCAL, default_file_availability_provider, provider_name_for_path
from app.models import FileInventory,ScanMetrics
LOGGER=logging.getLogger(__name__)
ID_NAMESPACE=uuid.UUID("90f69ee3-6b15-4d04-95d6-7b53963c9f8d")
class FolderScanner:
    """Metadata-first scanner; never parses document content."""
    def __init__(self,repository:MetadataRepository,batch_size:int=1000,hash_workers:int=4,availability_provider=None)->None:
        self.repository=repository; self.batch_size=batch_size; self.hash_workers=max(1,hash_workers); self.availability_provider=availability_provider or default_file_availability_provider()
    def scan(self,root:Path,storage_hint:str="unknown")->ScanMetrics:
        started=time.perf_counter(); root=root.expanduser().resolve(strict=True)
        if not root.is_dir(): raise NotADirectoryError(root)
        if storage_hint=="unknown":
            detected=provider_name_for_path(root)
            storage_hint="icloud" if detected=="icloud" else ("cloud-backed" if detected=="cloud" else storage_hint)
        root_path=str(root); root_key=os.path.normcase(root_path); root_id=str(uuid.uuid5(ID_NAMESPACE,root_key)); scan_id=self.repository.begin_scan(root_id,root_path,storage_hint); existing=self.repository.existing_sources(root_id); m=ScanMetrics(scan_id=scan_id); batch=[]; traversal=time.perf_counter()
        for directory,_,filenames in os.walk(root,onerror=lambda e:self.repository.record_error(scan_id,str(getattr(e,"filename",root_path)),e)):
            for filename in filenames:
                meta=time.perf_counter(); path=Path(directory)/filename
                try:
                    stat=path.stat(); absolute=str(path.absolute()); key=os.path.normcase(absolute); old=existing.get(key); change="UNCHANGED" if old and old["size_bytes"]==stat.st_size and old["modified_time"]==stat.st_mtime else ("MODIFIED" if old else "NEW"); ext=path.suffix.lower(); support=support_status(ext); sid=str(uuid.uuid5(ID_NAMESPACE,key)); did=str(old["document_id"]) if old else str(uuid.uuid5(ID_NAMESPACE,"source:"+sid)); availability=self.availability_provider.get_availability(path); batch.append(FileInventory(sid,did,Path(absolute),filename,ext,stat.st_size,getattr(stat,"st_ctime",None),stat.st_mtime,support,change,availability.status,availability.source_label,{"availability_provider":availability.provider,"availability_reason":availability.reason})); m.files_seen+=1; m.bytes_seen+=stat.st_size; setattr(m,support.lower()+"_files",getattr(m,support.lower()+"_files")+1); setattr(m,change.lower()+"_files",getattr(m,change.lower()+"_files")+1); m.metadata_seconds+=time.perf_counter()-meta
                    if len(batch)>=self.batch_size: t=time.perf_counter(); self.repository.persist_inventory(batch,root_id,scan_id,root_path); m.database_seconds+=time.perf_counter()-t; batch.clear()
                except OSError as error: LOGGER.warning("Cannot inventory %s: %s",path,error); self.repository.record_error(scan_id,str(path),error)
        m.traversal_seconds=max(0,time.perf_counter()-traversal-m.metadata_seconds-m.database_seconds)
        if batch: t=time.perf_counter(); self.repository.persist_inventory(batch,root_id,scan_id,root_path); m.database_seconds+=time.perf_counter()-t
        candidates=self.repository.duplicate_size_candidates(scan_id); partials=[]; groups={}; t=time.perf_counter()
        pending=[r for r in candidates if not r["partial_fingerprint"] and r["availability_status"]==AVAILABLE_LOCAL]
        def partial(row): return row,partial_fingerprint(Path(row["absolute_path"]),row["size_bytes"])
        with ThreadPoolExecutor(max_workers=self.hash_workers) as pool:
            calculated={r["source_id"]:result for r,result in pool.map(partial,pending)}
        for row in candidates:
            result=calculated.get(row["source_id"]); digest=result.digest if result else row["partial_fingerprint"]
            if result: m.partial_hash_files+=1; m.partial_hash_bytes+=result.bytes_read; partials.append((row["source_id"],digest))
            groups.setdefault(digest,[]).append(row)
        fulls=[]
        full_pending=[row for group in groups.values() if len(group)>1 for row in group if not row["canonical_hash"] and row["availability_status"]==AVAILABLE_LOCAL]
        def complete(row): return row,full_hash(Path(row["absolute_path"]))
        with ThreadPoolExecutor(max_workers=self.hash_workers) as pool:
            for row,result in pool.map(complete,full_pending): m.full_hash_files+=1; m.full_hash_bytes+=result.bytes_read; fulls.append((row["source_id"],result.digest))
        m.hashing_seconds=time.perf_counter()-t; t=time.perf_counter(); self.repository.save_fingerprints(partials,fulls); m.duplicate_candidates,m.confirmed_duplicates=self.repository.resolve_documents_and_jobs(root_id); m.database_seconds+=time.perf_counter()-t; m.total_seconds=time.perf_counter()-started; self.repository.finish_scan(m); m.total_seconds=time.perf_counter()-started; return m
