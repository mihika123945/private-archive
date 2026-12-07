from __future__ import annotations

import os
import platform
from dataclasses import dataclass
from pathlib import Path


APP_NAME = "PrivateArchive"


@dataclass(frozen=True)
class RuntimePaths:
    app_data_dir: Path
    data_dir: Path
    database_path: Path
    index_dir: Path
    cache_dir: Path
    log_dir: Path
    temp_dir: Path
    config_dir: Path
    guides_dir: Path
    runtime_dir: Path
    backups_dir: Path

    def ensure(self) -> None:
        for path in (
            self.app_data_dir,
            self.data_dir,
            self.index_dir,
            self.cache_dir,
            self.log_dir,
            self.temp_dir,
            self.config_dir,
            self.guides_dir,
            self.runtime_dir,
            self.backups_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)


def get_app_data_dir() -> Path:
    override = os.getenv("PRIVATE_ARCHIVE_HOME", "").strip()
    if override:
        return Path(override).expanduser()
    if platform.system().lower() == "windows":
        base = os.getenv("LOCALAPPDATA", "").strip()
        if base:
            return Path(base) / APP_NAME
    return Path.home() / ".private_archive"


def get_runtime_paths(app_data_dir: Path | None = None) -> RuntimePaths:
    root = (app_data_dir or get_app_data_dir()).expanduser()
    return RuntimePaths(
        app_data_dir=root,
        data_dir=root / "data",
        database_path=root / "data" / "archive.db",
        index_dir=root / "indexes",
        cache_dir=root / "cache",
        log_dir=root / "logs",
        temp_dir=root / "temp",
        config_dir=root / "config",
        guides_dir=root / "guides",
        runtime_dir=root / "runtime",
        backups_dir=root / "backups",
    )
