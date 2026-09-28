from __future__ import annotations
import argparse,random,tempfile
from pathlib import Path
from app.database import MetadataRepository
from app.ingestion import FolderScanner
def generate(root:Path,count:int,size:int,duplicate_every:int)->None:
    extensions=[".txt",".pdf",".zip",".bin"]; payloads={}
    for i in range(count):
        folder=root/f"group_{i%50:02}"; folder.mkdir(exist_ok=True); key=i//duplicate_every if duplicate_every and i%duplicate_every==0 else i; data=payloads.setdefault(key,random.Random(key).randbytes(size)); (folder/f"file_{i:06}{extensions[i%4]}").write_bytes(data)
def show(label,m)->None: print(f"{label}: files={m.files_seen} bytes={m.bytes_seen} total={m.total_seconds:.3f}s files/s={m.files_per_second:.1f} db={m.database_seconds:.3f}s hash={m.hashing_seconds:.3f}s partial={m.partial_hash_files}/{m.partial_hash_bytes}B full={m.full_hash_files}/{m.full_hash_bytes}B duplicates={m.confirmed_duplicates}")
def main()->None:
    p=argparse.ArgumentParser(); p.add_argument("--files",type=int,default=1000); p.add_argument("--size",type=int,default=1024); p.add_argument("--duplicate-every",type=int,default=20); p.add_argument("--hash-workers",type=int,default=4); p.add_argument("--keep",type=Path); args=p.parse_args(); context=tempfile.TemporaryDirectory() if args.keep is None else None; base=args.keep or Path(context.name); root=base/"archive"; root.mkdir(parents=True,exist_ok=True); generate(root,args.files,args.size,args.duplicate_every); repo=MetadataRepository(base/"benchmark.db"); repo.initialize(); scanner=FolderScanner(repo,hash_workers=args.hash_workers); show("initial",scanner.scan(root,"benchmark filesystem")); show("incremental",scanner.scan(root,"benchmark filesystem"))
if __name__=="__main__": main()
