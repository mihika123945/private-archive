from __future__ import annotations
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

@dataclass(frozen=True)
class FileInventory:
    source_id: str; document_id: str; absolute_path: Path; filename: str; extension: str
    size_bytes: int; created_time: float | None; modified_time: float
    support_status: str; change_status: str
    availability_status: str = "AVAILABLE"
    source_location: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

@dataclass
class ScanMetrics:
    scan_id: int = 0; files_seen: int = 0; bytes_seen: int = 0
    supported_files: int = 0; deferred_files: int = 0; unsupported_files: int = 0
    new_files: int = 0; modified_files: int = 0; unchanged_files: int = 0; missing_files: int = 0
    duplicate_candidates: int = 0; confirmed_duplicates: int = 0
    partial_hash_files: int = 0; partial_hash_bytes: int = 0
    full_hash_files: int = 0; full_hash_bytes: int = 0
    traversal_seconds: float = 0.0; metadata_seconds: float = 0.0
    database_seconds: float = 0.0; hashing_seconds: float = 0.0; total_seconds: float = 0.0
    @property
    def files_per_second(self) -> float: return self.files_seen / self.total_seconds if self.total_seconds else 0.0
    @property
    def megabytes_per_second(self) -> float: return self.bytes_seen / 1_048_576 / self.total_seconds if self.total_seconds else 0.0
