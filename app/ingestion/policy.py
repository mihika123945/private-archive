from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field
from enum import StrEnum

from app.connectors.models import SourceItem
from app.ingestion.capabilities import DEFERRED, DEFERRED_MEDIA, SUPPORTED_STRUCTURED, SUPPORTED_WITH_OCR, capability_for


class ProcessingLevel(StrEnum):
    IGNORE = "IGNORE"
    METADATA_ONLY = "METADATA_ONLY"
    EXTRACT_TEXT = "EXTRACT_TEXT"
    FULL_INDEX = "FULL_INDEX"


class PrivacyLevel(StrEnum):
    LOCAL_ONLY = "LOCAL_ONLY"
    CLOUD_ALLOWED = "CLOUD_ALLOWED"
    DO_NOT_PROCESS = "DO_NOT_PROCESS"


class ProgressiveState(StrEnum):
    DISCOVERED = "DISCOVERED"
    METADATA_INDEXED = "METADATA_INDEXED"
    TEXT_EXTRACTED = "TEXT_EXTRACTED"
    OCR_REQUIRED = "OCR_REQUIRED"
    OCR_COMPLETE = "OCR_COMPLETE"
    FULLY_INDEXED = "FULLY_INDEXED"
    DEFERRED = "DEFERRED"
    LOW_CONFIDENCE = "LOW_CONFIDENCE"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    PASSWORD_REQUIRED = "PASSWORD_REQUIRED"
    FAILED = "FAILED"


SENSITIVE_CATEGORIES = {
    "financial",
    "identity",
    "medical",
    "legal",
    "password_or_secret",
    "personal_correspondence",
    "photos",
    "general",
    "unknown",
}


@dataclass
class PolicyRule:
    name: str
    processing_level: ProcessingLevel | None = None
    privacy_level: PrivacyLevel | None = None
    source_scope: str | None = None
    include_patterns: list[str] = field(default_factory=list)
    exclude_patterns: list[str] = field(default_factory=list)
    allowed_extensions: list[str] = field(default_factory=list)
    excluded_extensions: list[str] = field(default_factory=list)
    max_file_size: int | None = None
    connector_type: str | None = None
    connector_id: str | None = None
    folder_prefix: str | None = None
    labels: list[str] = field(default_factory=list)
    sensitivity: str | None = None

    def matches(self, item: SourceItem) -> bool:
        text = " ".join(str(x or "") for x in (item.display_name, item.original_filename, item.relative_path, item.source_location)).lower()
        ext = item.extension.lower()
        if self.connector_type and self.connector_type != item.connector_type:
            return False
        if self.connector_id and self.connector_id != item.connector_id:
            return False
        if self.folder_prefix and not (item.relative_path or "").lower().startswith(self.folder_prefix.lower()):
            return False
        if self.allowed_extensions and ext not in {x.lower() for x in self.allowed_extensions}:
            return False
        if self.excluded_extensions and ext in {x.lower() for x in self.excluded_extensions}:
            return False
        if self.max_file_size is not None and item.size_bytes is not None and item.size_bytes > self.max_file_size:
            return False
        if self.include_patterns and not any(fnmatch.fnmatch(text, p.lower()) for p in self.include_patterns):
            return False
        if self.exclude_patterns and any(fnmatch.fnmatch(text, p.lower()) for p in self.exclude_patterns):
            return False
        item_labels = {str(x).lower() for x in item.metadata.get("labels", [])}
        if self.labels and not item_labels.intersection({x.lower() for x in self.labels}):
            return False
        return True


@dataclass
class IngestionPolicy:
    processing_level: ProcessingLevel = ProcessingLevel.METADATA_ONLY
    privacy_level: PrivacyLevel = PrivacyLevel.LOCAL_ONLY
    source_scope: str | None = None
    include_patterns: list[str] = field(default_factory=list)
    exclude_patterns: list[str] = field(default_factory=list)
    allowed_extensions: list[str] = field(default_factory=list)
    excluded_extensions: list[str] = field(default_factory=list)
    max_file_size: int | None = None
    date_range: tuple[str | None, str | None] = (None, None)
    folder_rules: list[PolicyRule] = field(default_factory=list)
    email_rules: list[PolicyRule] = field(default_factory=list)
    image_rules: list[PolicyRule] = field(default_factory=list)
    connector_rules: list[PolicyRule] = field(default_factory=list)
    item_overrides: dict[str, PolicyRule] = field(default_factory=dict)
    global_rules: list[PolicyRule] = field(default_factory=list)


@dataclass(frozen=True)
class PolicyDecision:
    processing_level: ProcessingLevel
    privacy_level: PrivacyLevel
    progressive_state: ProgressiveState
    sensitivity: str
    reason: str
    matched_rule: str
    requires_content_download: bool
    requires_parse: bool
    requires_ocr: bool
    requires_embedding: bool


@dataclass
class ProcessingBudget:
    max_files_per_sync: int | None = None
    max_bytes_downloaded_per_sync: int | None = None
    max_individual_file_size: int | None = 100 * 1024 * 1024
    max_ocr_pages_per_document: int | None = 25
    max_items_promoted: int = 10


class PolicyEngine:
    """Precedence: item override > folder/label/source rule > connector rule > global default."""

    def __init__(self, policy: IngestionPolicy | None = None) -> None:
        self.policy = policy or IngestionPolicy()

    def evaluate(self, item: SourceItem, target_level: ProcessingLevel | None = None) -> PolicyDecision:
        capability = capability_for(item.extension)
        processing = self.policy.processing_level
        privacy = self.policy.privacy_level
        sensitivity = self._sensitivity(item)
        reason = "global default"
        matched = "global_default"

        for rule in self._rules_for(item):
            if rule.matches(item):
                processing = rule.processing_level or processing
                privacy = rule.privacy_level or privacy
                sensitivity = rule.sensitivity or sensitivity
                reason = f"matched policy rule: {rule.name}"
                matched = rule.name
                break

        if target_level:
            processing = target_level
            reason = f"explicit promotion to {target_level.value}"
            matched = "promotion_override"

        if privacy == PrivacyLevel.DO_NOT_PROCESS:
            processing = ProcessingLevel.IGNORE
        elif item.is_folder:
            processing = ProcessingLevel.METADATA_ONLY
        elif capability.status in {DEFERRED, DEFERRED_MEDIA} and processing != ProcessingLevel.IGNORE:
            processing = ProcessingLevel.METADATA_ONLY
            reason = capability.notes or "format deferred"
            matched = "file_capability"

        if capability.status == SUPPORTED_STRUCTURED and processing == ProcessingLevel.EXTRACT_TEXT:
            processing = ProcessingLevel.FULL_INDEX
            reason = "structured file default"
        if capability.status == SUPPORTED_WITH_OCR and matched == "global_default":
            processing = ProcessingLevel.METADATA_ONLY
            reason = "image default policy"

        state = self._state(processing, capability.status, privacy)
        requires_download = processing in {ProcessingLevel.EXTRACT_TEXT, ProcessingLevel.FULL_INDEX}
        requires_parse = requires_download
        requires_ocr = requires_download and capability.status == SUPPORTED_WITH_OCR
        requires_embedding = processing == ProcessingLevel.FULL_INDEX
        return PolicyDecision(processing, privacy, state, sensitivity, reason, matched, requires_download, requires_parse, requires_ocr, requires_embedding)

    def _rules_for(self, item: SourceItem) -> list[PolicyRule]:
        return (
            ([self.policy.item_overrides[item.source_item_id]] if item.source_item_id in self.policy.item_overrides else [])
            + self.policy.folder_rules
            + self.policy.email_rules
            + self.policy.image_rules
            + self.policy.connector_rules
            + self.policy.global_rules
        )

    def _state(self, processing: ProcessingLevel, capability_status: str, privacy: PrivacyLevel) -> ProgressiveState:
        if privacy == PrivacyLevel.DO_NOT_PROCESS or processing == ProcessingLevel.IGNORE:
            return ProgressiveState.DISCOVERED
        if capability_status in {DEFERRED, DEFERRED_MEDIA}:
            return ProgressiveState.DEFERRED
        if processing == ProcessingLevel.METADATA_ONLY:
            return ProgressiveState.METADATA_INDEXED
        return ProgressiveState.DISCOVERED

    def _sensitivity(self, item: SourceItem) -> str:
        explicit = item.metadata.get("sensitivity")
        if explicit in SENSITIVE_CATEGORIES:
            return explicit
        path = " ".join(str(x or "").lower() for x in (item.relative_path, item.display_name, item.source_location))
        if any(x in path for x in ("password", "secret", "credential")):
            return "password_or_secret"
        if any(x in path for x in ("tax", "bank", "investment", "statement", "finance")):
            return "financial"
        if item.connector_type == "gmail":
            return "personal_correspondence"
        if item.extension.lower() in {".jpg", ".jpeg", ".png", ".tiff", ".tif", ".bmp", ".heic", ".heif"}:
            return "photos"
        return "unknown"
