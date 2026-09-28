from __future__ import annotations
import hashlib
from dataclasses import dataclass
from pathlib import Path

FINGERPRINT_BLOCK_SIZE = 64 * 1024
@dataclass(frozen=True)
class HashResult:
    digest: str
    bytes_read: int

def full_hash(path: Path, block_size: int = 1024 * 1024) -> HashResult:
    digest=hashlib.sha256(); bytes_read=0
    with path.open("rb") as stream:
        while block := stream.read(block_size): digest.update(block); bytes_read += len(block)
    return HashResult(digest.hexdigest(), bytes_read)

def sha256_file(path: Path, block_size: int = 1024 * 1024) -> str: return full_hash(path, block_size).digest

def partial_fingerprint(path: Path, size_bytes: int, block_size: int = FINGERPRINT_BLOCK_SIZE) -> HashResult:
    """Hash size plus first/last 64 KiB; candidate filter only, never identity proof."""
    digest=hashlib.sha256(); digest.update(size_bytes.to_bytes(16,"big")); bytes_read=0
    with path.open("rb") as stream:
        first=stream.read(block_size); digest.update(first); bytes_read += len(first)
        if size_bytes > block_size:
            stream.seek(max(block_size,size_bytes-block_size)); last=stream.read(block_size)
            digest.update(last); bytes_read += len(last)
    return HashResult(digest.hexdigest(),bytes_read)
