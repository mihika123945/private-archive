from __future__ import annotations
import argparse
from pathlib import Path
from app.chunking import ChunkingService
from app.database import MetadataRepository
from app.embeddings import EmbeddingService,HashEmbeddingProvider,SentenceTransformerProvider
from app.parsers.registry import ParserRegistry
from app.parsers.service import ParseWorker
def main():
    p=argparse.ArgumentParser(); p.add_argument("--db",type=Path,default=Path("data/metadata.db")); p.add_argument("--image-ocr",action="store_true"); p.add_argument("--hash-embeddings",action="store_true"); args=p.parse_args(); repo=MetadataRepository(args.db); print("parse",ParseWorker(repo,ParserRegistry(args.image_ocr)).run(100000)); print("chunks",ChunkingService(repo).run()); provider=HashEmbeddingProvider() if args.hash_embeddings else SentenceTransformerProvider(); print("embeddings",EmbeddingService(repo,provider).run())
if __name__=="__main__": main()
