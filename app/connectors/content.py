from __future__ import annotations

import hashlib
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from app.config import Settings
from app.connectors.base import SourceConnector
from app.connectors.models import SourceItem


class CacheGuardError(RuntimeError):
    pass


@dataclass(frozen=True)
class CacheTelemetry:
    total_bytes: int
    retained_bytes: int
    temporary_bytes: int
    active_bytes: int
    releasable_bytes: int
    part_bytes: int
    free_bytes: int
    max_bytes: int
    min_free_bytes: int


@dataclass(frozen=True)
class CacheFileDecision:
    path: str
    status: str
    bytes: int
    reason: str


@dataclass
class CacheReconciliationReport:
    managed_files_before: int = 0
    managed_bytes_before: int = 0
    released_files: int = 0
    released_bytes: int = 0
    retained_files: int = 0
    retained_bytes: int = 0
    unknown_files: int = 0
    decisions: list[CacheFileDecision] = field(default_factory=list)


class ContentAccessor:
    def __init__(
        self,
        cache_root: Path,
        max_cache_bytes: int | None = None,
        min_free_bytes: int | None = None,
        max_single_file_bytes: int | None = None,
    ) -> None:
        settings = Settings.from_environment()
        self.cache_root = cache_root
        self.max_cache_bytes = int(max_cache_bytes if max_cache_bytes is not None else settings.cache_max_bytes)
        self.min_free_bytes = int(min_free_bytes if min_free_bytes is not None else settings.cache_min_free_bytes)
        self.max_single_file_bytes = int(max_single_file_bytes if max_single_file_bytes is not None else settings.max_single_file_bytes)
        self.cache_root.mkdir(parents=True, exist_ok=True)
        self.cleanup_stale_partials()

    def materialize(self, connector: SourceConnector, item: SourceItem) -> Path:
        estimated = int(item.size_bytes or 0)
        self.ensure_can_materialize(estimated)
        path = self.cache_path(item)
        part = path.with_name(path.name + ".part")
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with connector.open_content(item) as source, part.open("wb") as target:
                shutil.copyfileobj(source, target, length=1024 * 1024)
            actual = part.stat().st_size
            self.ensure_can_materialize(actual)
            os.replace(part, path)
            return path
        except Exception:
            try:
                part.unlink()
            except FileNotFoundError:
                pass
            raise

    def cache_path(self, item: SourceItem) -> Path:
        safe_ext = item.extension if item.extension.startswith(".") else ""
        safe_name = re.sub(r'[<>:"/\\|?*]+', "_", item.external_id)
        if len(safe_name) > 120:
            digest = hashlib.sha256(item.external_id.encode("utf-8")).hexdigest()[:16]
            safe_name = f"{safe_name[:96]}_{digest}"
        return self.cache_root / item.connector_type / item.connector_id.replace(":", "_") / f"{safe_name}{safe_ext}"

    def ensure_can_materialize(self, estimated_bytes: int) -> None:
        if estimated_bytes and estimated_bytes > self.max_single_file_bytes:
            raise CacheGuardError("File is larger than the configured maximum single-file processing size.")
        usage = self.telemetry()
        if usage.total_bytes + max(0, estimated_bytes) > self.max_cache_bytes:
            raise CacheGuardError("Not enough cache capacity to safely process this item.")
        if usage.free_bytes - max(0, estimated_bytes) < self.min_free_bytes:
            raise CacheGuardError("Not enough free disk space to safely process this item.")

    def release(self, path: Path | str | None) -> bool:
        if not path:
            return False
        candidate = Path(path).resolve()
        root = self.cache_root.resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            return False
        try:
            candidate.unlink()
            return True
        except FileNotFoundError:
            return False

    def cleanup_stale_partials(self) -> int:
        removed = 0
        if not self.cache_root.exists():
            return 0
        for part in self.cache_root.rglob("*.part"):
            try:
                part.unlink()
                removed += 1
            except OSError:
                pass
        return removed

    def telemetry(self) -> CacheTelemetry:
        total = retained = temporary = active = releasable = part_bytes = 0
        if self.cache_root.exists():
            for path in self.cache_root.rglob("*"):
                if not path.is_file():
                    continue
                size = path.stat().st_size
                total += size
                if path.name.endswith(".part"):
                    active += size
                    part_bytes += size
                else:
                    temporary += size
                    releasable += size
        usage = shutil.disk_usage(self.cache_root)
        return CacheTelemetry(total, retained, temporary, active, releasable, part_bytes, usage.free, self.max_cache_bytes, self.min_free_bytes)

    def remove(self, path: Path) -> None:
        self.release(path)


def release_confirmed_releasable(repository, cache: ContentAccessor) -> int:
    released = 0
    with repository.connect() as db:
        rows = db.execute("""SELECT si.source_item_id,si.source_id,si.cache_path,si.cache_bytes,si.document_id
            FROM source_items si
            WHERE si.storage_mode='PROCESS_AND_RELEASE'
              AND si.progressive_state='FULLY_INDEXED'
              AND si.cache_path IS NOT NULL""").fetchall()
    for row in rows:
        if not _durable_index(repository, row["document_id"]):
            continue
        path = Path(row["cache_path"])
        size = path.stat().st_size if path.exists() else int(row["cache_bytes"] or 0)
        if cache.release(path) or not path.exists():
            repository.update_cache_state(row["source_item_id"], row["source_id"], "RELEASED", str(path), 0)
            released += size
    cache.cleanup_stale_partials()
    return released


def reconcile_managed_cache(repository, cache: ContentAccessor, apply: bool = True) -> CacheReconciliationReport:
    report = CacheReconciliationReport()
    root = cache.cache_root.resolve()
    if not root.exists():
        return report
    db_rows = _cache_rows_by_path(repository)
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        try:
            resolved = path.resolve()
            resolved.relative_to(root)
        except (OSError, ValueError):
            report.unknown_files += 1
            report.decisions.append(CacheFileDecision(str(path), "UNKNOWN", 0, "not safely within managed cache root"))
            continue
        size = path.stat().st_size
        report.managed_files_before += 1
        report.managed_bytes_before += size
        decision = _classify_cache_file(repository, path, size, db_rows.get(str(resolved)))
        report.decisions.append(decision)
        if decision.status in {"SAFE_TO_RELEASE", "ORPHANED"}:
            if apply and cache.release(path):
                _mark_cache_rows_released(repository, db_rows.get(str(resolved)), str(path))
                report.released_files += 1
                report.released_bytes += size
            elif not apply:
                report.released_files += 1
                report.released_bytes += size
        elif decision.status in {"ACTIVE", "RETAIN_REQUIRED"}:
            if apply and decision.status == "RETAIN_REQUIRED":
                _mark_cache_rows_retained(repository, db_rows.get(str(resolved)), str(path), size)
            report.retained_files += 1
            report.retained_bytes += size
        else:
            report.unknown_files += 1
    return report


def _cache_rows_by_path(repository) -> dict[str, list[dict]]:
    rows_by_path: dict[str, list[dict]] = {}
    with repository.connect() as db:
        rows = db.execute("""SELECT si.source_item_id,si.source_id,si.cache_path,si.cache_state,si.cache_bytes,si.storage_mode,si.progressive_state,si.document_id
            FROM source_items si
            WHERE si.cache_path IS NOT NULL""").fetchall()
    for row in rows:
        try:
            key = str(Path(row["cache_path"]).resolve())
        except OSError:
            key = str(Path(row["cache_path"]))
        rows_by_path.setdefault(key, []).append(dict(row))
    return rows_by_path


def _classify_cache_file(repository, path: Path, size: int, rows: list[dict] | None) -> CacheFileDecision:
    if path.name.endswith(".part"):
        return CacheFileDecision(str(path), "ORPHANED", size, "interrupted temporary download")
    if not rows:
        return CacheFileDecision(str(path), "ORPHANED", size, "file is inside managed cache but no DB row references it")
    if any(row.get("storage_mode") == "KEEP_LOCAL_COPY" for row in rows):
        return CacheFileDecision(str(path), "RETAIN_REQUIRED", size, "KEEP_LOCAL_COPY")
    states = {str(row.get("progressive_state") or "") for row in rows}
    cache_states = {str(row.get("cache_state") or "") for row in rows}
    if states.intersection({"LOW_CONFIDENCE", "NEEDS_REVIEW", "PASSWORD_REQUIRED", "FAILED"}):
        return CacheFileDecision(str(path), "RETAIN_REQUIRED", size, "review/failure state requires retention")
    if cache_states.intersection({"PROCESSING", "MATERIALIZED"}) and "FULLY_INDEXED" not in states:
        return CacheFileDecision(str(path), "ACTIVE", size, "materialized content has not reached durable indexing")
    if cache_states.issubset({"RELEASED", "NOT_MATERIALIZED", "RELEASABLE"}) and not cache_states.intersection({"MATERIALIZED", "PROCESSING", "RETAINED"}):
        return CacheFileDecision(str(path), "SAFE_TO_RELEASE", size, "DB says temporary cache is released or not materialized")
    for row in rows:
        if row.get("storage_mode") == "PROCESS_AND_RELEASE" and row.get("progressive_state") == "FULLY_INDEXED" and _durable_index(repository, row.get("document_id")):
            return CacheFileDecision(str(path), "SAFE_TO_RELEASE", size, "durably indexed PROCESS_AND_RELEASE content")
    if "RETAINED" in cache_states:
        return CacheFileDecision(str(path), "RETAIN_REQUIRED", size, "DB cache state retained")
    return CacheFileDecision(str(path), "UNKNOWN", size, "cache state is not safely classifiable")


def _mark_cache_rows_released(repository, rows: list[dict] | None, path: str) -> None:
    if not rows:
        return
    for row in rows:
        repository.update_cache_state(row.get("source_item_id"), row.get("source_id"), "RELEASED", path, 0)


def _mark_cache_rows_retained(repository, rows: list[dict] | None, path: str, size: int) -> None:
    if not rows:
        return
    for row in rows:
        repository.update_cache_state(row.get("source_item_id"), row.get("source_id"), "RETAINED", path, size)


def _durable_index(repository, document_id: str | None) -> bool:
    if not document_id:
        return False
    with repository.connect() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunks'").fetchone():
            return False
        parsed = db.execute("SELECT status FROM parsed_documents WHERE document_id=?", (document_id,)).fetchone()
        chunks = db.execute("SELECT COUNT(*) FROM chunks WHERE document_id=?", (document_id,)).fetchone()[0]
        embeddings = db.execute("""SELECT COUNT(*) FROM embeddings e JOIN chunks c USING(chunk_id)
            WHERE c.document_id=? AND e.text_hash=c.text_hash""", (document_id,)).fetchone()[0]
        return bool(parsed and parsed["status"] == "PARSED" and chunks > 0 and embeddings >= chunks)
