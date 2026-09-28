from __future__ import annotations
import hashlib,os,time
from pathlib import Path
from app.database import MetadataRepository
from app.deduplication import full_hash,partial_fingerprint,sha256_file
from app.ingestion import FolderScanner
def setup(tmp_path:Path):
    repo=MetadataRepository(tmp_path/"state.db"); repo.initialize(); return FolderScanner(repo,batch_size=2),repo
def rows(repo): return repo.list_sources()
def test_hashing(tmp_path):
    p=tmp_path/"a"; p.write_bytes(b"abc"); assert sha256_file(p)==hashlib.sha256(b"abc").hexdigest(); assert full_hash(p).bytes_read==3
def test_recursive_nested_and_empty(tmp_path):
    root=tmp_path/"r"; (root/"a"/"empty").mkdir(parents=True); (root/"a"/"x.txt").write_text("x"); s,r=setup(tmp_path); assert s.scan(root).files_seen==1; assert rows(r)[0]["filename"]=="x.txt"
def test_all_files_recorded_and_classified(tmp_path):
    root=tmp_path/"r"; root.mkdir(); (root/"a.pdf").write_bytes(b"a"); (root/"b.zip").write_bytes(b"b"); (root/"c.xyz").write_bytes(b"c"); s,r=setup(tmp_path); m=s.scan(root); assert (m.supported_files,m.deferred_files,m.unsupported_files)==(1,1,1); assert len(rows(r))==3
def test_large_sparse_file_metadata_only(tmp_path):
    root=tmp_path/"r"; root.mkdir(); p=root/"huge.bin"
    # Sparse-file creation is not consistently sparse on Windows, so keep the
    # fixture modest; the scanner uses stat's arbitrary-size integer unchanged.
    with p.open("wb") as f: f.truncate(128*1024**2)
    s,_=setup(tmp_path); m=s.scan(root); assert m.bytes_seen==128*1024**2; assert m.partial_hash_bytes==m.full_hash_bytes==0
def test_incremental_new_unchanged_modified_missing(tmp_path):
    root=tmp_path/"r"; root.mkdir(); p=root/"a.txt"; p.write_text("one"); s,r=setup(tmp_path); assert s.scan(root).new_files==1; assert s.scan(root).unchanged_files==1
    time.sleep(.01); p.write_text("changed"); os.utime(p,None); assert s.scan(root).modified_files==1
    (root/"b.txt").write_text("new"); assert s.scan(root).new_files==1
    p.unlink(); assert s.scan(root).missing_files==1; assert any(x["availability_status"]=="MISSING" for x in rows(r))
def test_same_size_not_duplicate(tmp_path):
    root=tmp_path/"r"; root.mkdir(); (root/"a.txt").write_bytes(b"aaaa"); (root/"b.txt").write_bytes(b"bbbb"); s,_=setup(tmp_path); m=s.scan(root); assert m.partial_hash_files==2; assert m.full_hash_files==0; assert m.confirmed_duplicates==0
def test_exact_duplicates_names_directories_and_canonical(tmp_path):
    root=tmp_path/"r"; (root/"x").mkdir(parents=True); (root/"y").mkdir(); data=b"duplicate"*20000; (root/"x"/"a.txt").write_bytes(data); (root/"y"/"renamed.md").write_bytes(data); s,r=setup(tmp_path); m=s.scan(root); found=rows(r); assert m.full_hash_files==2; assert m.confirmed_duplicates==1; assert len({x["document_id"] for x in found})==1; assert found[0]["document_status"]=="DUPLICATE_CONFIRMED"
def test_partial_fingerprint_logic(tmp_path):
    a=tmp_path/"a"; b=tmp_path/"b"; a.write_bytes(b"a"*70000+b"x"); b.write_bytes(b"a"*70000+b"y"); assert partial_fingerprint(a,a.stat().st_size).digest!=partial_fingerprint(b,b.stat().st_size).digest
def test_full_hash_confirmation_not_partial_only(tmp_path):
    root=tmp_path/"r"; root.mkdir(); prefix=b"a"*65536; suffix=b"z"*65536; (root/"a.txt").write_bytes(prefix+b"1111"+suffix); (root/"b.txt").write_bytes(prefix+b"2222"+suffix); s,_=setup(tmp_path); m=s.scan(root); assert m.full_hash_files==2 and m.confirmed_duplicates==0
def test_batch_persistence_and_jobs(tmp_path):
    root=tmp_path/"r"; root.mkdir()
    for i in range(5): (root/f"{i}.txt").write_text(str(i))
    s,r=setup(tmp_path); s.scan(root)
    with r.connect() as db: assert db.execute("select count(*) from document_sources").fetchone()[0]==5; assert db.execute("select count(*) from processing_jobs").fetchone()[0]==5
def test_interrupted_scan_recovery(tmp_path):
    root=tmp_path/"r"; root.mkdir(); _,r=setup(tmp_path); first=r.begin_scan("root",str(root)); second=r.begin_scan("root",str(root))
    with r.connect() as db: assert db.execute("select status from scans where scan_id=?",(first,)).fetchone()[0]=="INTERRUPTED"; assert db.execute("select status from scans where scan_id=?",(second,)).fetchone()[0]=="RUNNING"
def test_source_files_not_modified(tmp_path):
    root=tmp_path/"r"; root.mkdir(); p=root/"a.txt"; p.write_bytes(b"safe"); before=(p.read_bytes(),p.stat().st_mtime_ns); s,_=setup(tmp_path); s.scan(root); assert (p.read_bytes(),p.stat().st_mtime_ns)==before
def test_scan_metrics_persist(tmp_path):
    root=tmp_path/"r"; root.mkdir(); (root/"a.txt").write_text("a"); s,r=setup(tmp_path); m=s.scan(root); saved=r.latest_scan(); assert saved["files_seen"]==1 and saved["total_seconds"]>=0 and m.files_per_second>0
def counts(repo):
    with repo.connect() as db: return tuple(db.execute(q).fetchone()[0] for q in ("select count(distinct document_id) from document_sources where availability_status='AVAILABLE'","select count(*) from document_sources","select count(*) from processing_jobs where status='PENDING'"))
def test_same_filename_different_same_size_are_independent(tmp_path):
    root=tmp_path/"r"; (root/"Tax 24-25").mkdir(parents=True); (root/"Tax 25-26").mkdir(); (root/"Tax 24-25"/"statement.pdf").write_bytes(b"year-2024"); (root/"Tax 25-26"/"statement.pdf").write_bytes(b"year-2025"); s,r=setup(tmp_path); s.scan(root); assert counts(r)==(2,2,2); assert {x["relative_path"] for x in rows(r)}=={str(Path("Tax 24-25")/"statement.pdf"),str(Path("Tax 25-26")/"statement.pdf")}
def test_global_different_names_same_content_one_job(tmp_path):
    a=tmp_path/"a"; b=tmp_path/"b"; a.mkdir(); b.mkdir(); data=b"identical-global"; (a/"statement.pdf").write_bytes(data); (b/"backup_8392.pdf").write_bytes(data); s,r=setup(tmp_path); s.scan(a); s.scan(b); assert counts(r)==(1,2,1)
def test_three_roots_and_new_root_reuse_canonical(tmp_path):
    roots=[tmp_path/x for x in "abc"]
    for i,root in enumerate(roots): root.mkdir(); (root/f"copy{i}.txt").write_bytes(b"same content")
    s,r=setup(tmp_path)
    for root in roots: s.scan(root)
    assert counts(r)==(1,3,1)
def test_duplicate_missing_availability_and_fallback(tmp_path):
    a=tmp_path/"a"; b=tmp_path/"b"; a.mkdir(); b.mkdir(); pa=a/"x.txt"; pb=b/"y.txt"; pa.write_text("same"); pb.write_text("same"); s,r=setup(tmp_path); s.scan(a); s.scan(b); did=rows(r)[0]["document_id"]; pa.unlink(); s.scan(a); assert r.preferred_source(did)["absolute_path"]==str(pb); pb.unlink(); s.scan(b)
    with r.connect() as db: assert db.execute("select availability_status from documents where document_id=?",(did,)).fetchone()[0]=="MISSING"
    assert len(rows(r))==2
def test_year_paths_do_not_canonicalize(tmp_path):
    root=tmp_path/"r"
    for year in (2023,2024,2025): p=root/"Taxes"/str(year); p.mkdir(parents=True); (p/"statement.pdf").write_bytes(f"record-{year}".encode())
    s,r=setup(tmp_path); s.scan(root); assert counts(r)==(3,3,3)
