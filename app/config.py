from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from app.demo import demo_runtime_root, is_demo_mode
from app.runtime.paths import get_runtime_paths


@dataclass(frozen=True)
class Settings:
    """Filesystem settings. All application state remains local."""

    data_dir: Path
    database_path: Path
    cache_max_bytes: int = 10 * 1024 * 1024 * 1024
    cache_min_free_bytes: int = 5 * 1024 * 1024 * 1024
    processing_batch_max_items: int = 25
    processing_batch_max_bytes: int = 1024 * 1024 * 1024
    max_single_file_bytes: int = 2 * 1024 * 1024 * 1024

    @classmethod
    def from_environment(cls) -> "Settings":
        if is_demo_mode():
            runtime = get_runtime_paths(demo_runtime_root())
            return cls(
                data_dir=runtime.data_dir,
                database_path=runtime.database_path,
                cache_max_bytes=_bytes_env("CACHE_MAX_BYTES", 10 * 1024 * 1024 * 1024),
                cache_min_free_bytes=_bytes_env("CACHE_MIN_FREE_BYTES", 5 * 1024 * 1024 * 1024),
                processing_batch_max_items=_int_env("PROCESSING_BATCH_MAX_ITEMS", 25),
                processing_batch_max_bytes=_bytes_env("PROCESSING_BATCH_MAX_BYTES", 1024 * 1024 * 1024),
                max_single_file_bytes=_bytes_env("MAX_SINGLE_FILE_BYTES", 2 * 1024 * 1024 * 1024),
            )
        data_override = os.getenv("LOCAL_RAG_DATA_DIR", "").strip()
        if data_override:
            data_dir = Path(data_override).expanduser()
            database_path = data_dir / "metadata.db"
        else:
            runtime = get_runtime_paths()
            data_dir = runtime.data_dir
            database_path = runtime.database_path
        return cls(
            data_dir=data_dir,
            database_path=database_path,
            cache_max_bytes=_bytes_env("CACHE_MAX_BYTES", 10 * 1024 * 1024 * 1024),
            cache_min_free_bytes=_bytes_env("CACHE_MIN_FREE_BYTES", 5 * 1024 * 1024 * 1024),
            processing_batch_max_items=_int_env("PROCESSING_BATCH_MAX_ITEMS", 25),
            processing_batch_max_bytes=_bytes_env("PROCESSING_BATCH_MAX_BYTES", 1024 * 1024 * 1024),
            max_single_file_bytes=_bytes_env("MAX_SINGLE_FILE_BYTES", 2 * 1024 * 1024 * 1024),
        )

    def ensure_directories(self) -> None:
        if is_demo_mode():
            get_runtime_paths(demo_runtime_root()).ensure()
        elif os.getenv("LOCAL_RAG_DATA_DIR", "").strip():
            self.data_dir.mkdir(parents=True, exist_ok=True)
        else:
            get_runtime_paths(self.data_dir.parent).ensure()


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _bytes_env(name: str, default: int) -> int:
    return _int_env(name, default)

