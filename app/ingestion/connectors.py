from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path

from app.connectors.base import ConnectorScope, SourceConnector
from app.connectors.content import ContentAccessor
from app.connectors.models import SourceItem
from app.database import MetadataRepository
from app.deduplication import full_hash
from app.ingestion.capabilities import support_status
from app.ingestion.policy import IngestionPolicy, PolicyDecision, PolicyEngine, ProcessingBudget, ProcessingLevel, PrivacyLevel


@dataclass
class ConnectorSyncMetrics:
    sync_run_id: int = 0
    status: str = "RUNNING"
    items_listed: int = 0
    items_new: int = 0
    items_modified: int = 0
    items_deleted: int = 0
    bytes_downloaded: int = 0
    attachments_found: int = 0
    messages_found: int = 0
    documents_canonicalized: int = 0
    duplicates_found: int = 0
    parse_jobs_created: int = 0
    failures: int = 0
    email_bodies_added: int = 0
    attachments_downloaded: int = 0
    deferred_unsupported: int = 0
    seconds: float = 0.0
    errors: list[str] = field(default_factory=list)
    paused_reason: str | None = None

    def as_db_metrics(self) -> dict[str, int]:
        return {k: int(getattr(self, k)) for k in (
            "items_listed","items_new","items_modified","items_deleted","bytes_downloaded",
            "attachments_found","messages_found","documents_canonicalized","duplicates_found",
            "parse_jobs_created","failures"
        )}


class ConnectorSyncService:
    def __init__(self, repository: MetadataRepository, cache_root: Path | None = None, policy: IngestionPolicy | None = None, budget: ProcessingBudget | None = None) -> None:
        self.repository = repository
        self.budget = budget or ProcessingBudget()
        self.cache = ContentAccessor(cache_root or repository.database_path.parent / "connector-cache", max_single_file_bytes=self.budget.max_individual_file_size)
        self.policy_engine = PolicyEngine(policy)
        self.repository.initialize()

    def sync(self, connector: SourceConnector, scope: ConnectorScope | None = None, account_id: str | None = None) -> ConnectorSyncMetrics:
        started = time.perf_counter()
        self.repository.ensure_connector(connector.connector_id, connector.connector_type, connector.display_name, "CONNECTED")
        cursor = self.repository.connector_cursor(connector.connector_id, account_id)
        run_id = self.repository.begin_sync_run(connector.connector_id, account_id, cursor)
        metrics = ConnectorSyncMetrics(sync_run_id=run_id)
        next_cursor = cursor
        try:
            if not connector.authenticate():
                raise PermissionError(f"{connector.connector_type} authentication failed")
            items, next_cursor = connector.get_changes(cursor, scope) if cursor else connector.list_items(scope, cursor)
            metrics.items_listed = len(items)
            for item in items:
                if self.budget.max_files_per_sync is not None and (metrics.items_new+metrics.items_modified+metrics.items_deleted) >= self.budget.max_files_per_sync:
                    metrics.status = "PAUSED"
                    metrics.paused_reason = "max files per sync reached"
                    break
                self._process_item(connector, item, run_id, metrics)
            if metrics.status != "PAUSED":
                metrics.status = "COMPLETE"
            self.repository.finish_sync_run(run_id, metrics.status, next_cursor, metrics=metrics.as_db_metrics(), error=metrics.paused_reason)
        except Exception as error:
            metrics.status = "FAILED"
            metrics.failures += 1
            metrics.errors.append(f"{type(error).__name__}: {error}")
            self.repository.finish_sync_run(run_id, "FAILED", next_cursor, str(error)[:1000], metrics.as_db_metrics())
        finally:
            metrics.seconds = time.perf_counter() - started
        return metrics

    def _process_item(self, connector: SourceConnector, item: SourceItem, sync_run_id: int, metrics: ConnectorSyncMetrics) -> None:
        try:
            if item.metadata.get("kind") == "message":
                metrics.messages_found += 1
                if item.metadata.get("body_materialized"):
                    metrics.email_bodies_added += 1
            if item.metadata.get("attachment_id"):
                metrics.attachments_found += 1
            decision = self.policy_engine.evaluate(item)
            if item.is_deleted:
                _, _, change = self.repository.persist_connector_source(item, None, None, support_status(item.extension), sync_run_id, decision)
                if change == "DELETED":
                    metrics.items_deleted += 1
                return
            if item.is_folder:
                self.repository.persist_connector_source(item, None, None, "DEFERRED", sync_run_id, decision)
                metrics.items_new += 1
                return
            if decision.privacy_level == PrivacyLevel.DO_NOT_PROCESS or decision.processing_level == ProcessingLevel.IGNORE:
                _, _, change = self.repository.persist_connector_source(item, None, None, "UNSUPPORTED", sync_run_id, decision)
                if change == "NEW": metrics.items_new += 1
                elif change == "MODIFIED": metrics.items_modified += 1
                return
            support = support_status(item.extension)
            cache_path = None
            digest = item.content_hash
            if self.budget.max_individual_file_size is not None and item.size_bytes is not None and item.size_bytes > self.budget.max_individual_file_size:
                decision = PolicyDecision(ProcessingLevel.METADATA_ONLY, decision.privacy_level, decision.progressive_state, decision.sensitivity, "max individual file size reached", "processing_budget", False, False, False, False)
            defer_materialization = bool(item.metadata.get("defer_materialization"))
            if decision.requires_content_download and support == "SUPPORTED" and not defer_materialization:
                if self.budget.max_bytes_downloaded_per_sync is not None and item.size_bytes and metrics.bytes_downloaded + item.size_bytes > self.budget.max_bytes_downloaded_per_sync:
                    metrics.paused_reason = "max bytes downloaded per sync reached"
                    return
                cache_path = self.cache.materialize(connector, item)
                result = full_hash(cache_path)
                digest = result.digest
                metrics.bytes_downloaded += result.bytes_read
                if item.metadata.get("attachment_id"):
                    metrics.attachments_downloaded += 1
                self._hash_same_size_candidates(result.bytes_read)
            elif defer_materialization and support == "SUPPORTED":
                digest = None
            elif support != "SUPPORTED":
                metrics.deferred_unsupported += 1
            document_id, _, change = self.repository.persist_connector_source(item, cache_path, digest, support, sync_run_id, decision)
            if document_id and support == "SUPPORTED" and decision.requires_parse:
                metrics.documents_canonicalized += 1
                metrics.parse_jobs_created += 1
            if change == "NEW":
                metrics.items_new += 1
            elif change == "MODIFIED":
                metrics.items_modified += 1
            elif change == "DELETED":
                metrics.items_deleted += 1
            elif change == "UNCHANGED" and digest:
                metrics.duplicates_found += 1
        except Exception as error:
            metrics.failures += 1
            metrics.errors.append(f"{item.external_id}: {type(error).__name__}: {error}")

    def _hash_same_size_candidates(self, size_bytes: int) -> None:
        fulls = []
        for row in self.repository.sources_missing_hash_by_size(size_bytes):
            path = Path(row["absolute_path"])
            if path.exists() and path.is_file():
                result = full_hash(path)
                fulls.append((row["source_id"], result.digest))
        if fulls:
            self.repository.save_fingerprints([], fulls)
            self.repository.resolve_documents_and_jobs("")
