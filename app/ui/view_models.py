from __future__ import annotations

import json
from pathlib import Path
from typing import Any


REVIEW_STATES = {"LOW_CONFIDENCE", "NEEDS_REVIEW", "PASSWORD_REQUIRED"}
READY_STATES = {"DISCOVERED", "METADATA_INDEXED", "TEXT_EXTRACTED"}


def friendly_state(state: str | None, target: str | None = None) -> str:
    raw = (state or "DISCOVERED").upper()
    requested = (target or "").upper()
    if raw == "FULLY_INDEXED":
        return "Searchable"
    if raw in REVIEW_STATES:
        return "Needs Review"
    if raw == "FAILED":
        return "Failed"
    if raw == "TEXT_EXTRACTED" and requested == "FULL_INDEX":
        return "Ready"
    if raw in READY_STATES:
        return "Ready"
    if raw in {"PROCESSING", "RUNNING", "PENDING"}:
        return "In Progress"
    if raw == "DEFERRED":
        return "Deferred"
    return raw.replace("_", " ").title()


def friendly_target(target: str | None) -> str:
    raw = (target or "METADATA_ONLY").upper()
    return {
        "METADATA_ONLY": "File details only",
        "EXTRACT_TEXT": "Text extraction",
        "FULL_INDEX": "Full search index",
        "DO_NOT_PROCESS": "Excluded",
    }.get(raw, raw.replace("_", " ").title())


def friendly_source(connector_type: str | None) -> str:
    raw = (connector_type or "local").lower()
    return {
        "local": "Local",
        "google_drive": "Google Drive",
        "gmail": "Gmail",
        "dropbox": "Dropbox",
        "outlook": "Outlook",
    }.get(raw, raw.replace("_", " ").title())


def friendly_type(extension: str | None, mime_type: str | None = None) -> str:
    ext = (extension or "").lower()
    mime = (mime_type or "").lower()
    if mime.startswith("message/") or "gmail" in mime:
        return "Email"
    if ext in {".csv", ".xls", ".xlsx"}:
        return "Spreadsheet"
    if ext in {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp"}:
        return "Image"
    if ext in {".pdf", ".doc", ".docx", ".md", ".txt", ".pptx"}:
        return "Document"
    return "File"


def status_group(label: str) -> str:
    if label in {"Searchable"}:
        return "Indexed"
    if label == "Needs Review":
        return "Needs Review"
    if label == "Failed":
        return "Failed"
    return "Ready"


def ocr_hint(extension: str | None) -> str:
    ext = (extension or "").lower()
    if ext in {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp"}:
        return "yes"
    if ext == ".pdf":
        return "selective"
    return "no"


def public_source_path(path: str | None) -> str:
    if not path:
        return ""
    normalized = path.replace("\\", "/").lower()
    if (
        ".cache" in normalized
        or "/privatearchive/cache/" in normalized
        or "data-real-validation" in normalized
    ):
        return Path(path).name
    return path


def source_option_label(account: dict[str, Any]) -> str:
    return str(account.get("email_address") or account.get("account_identifier") or account.get("account_id") or "")


def normalize_section_metadata(value: Any) -> dict[str, Any]:
    parsed = _parse_metadata_value(value)
    if parsed is None:
        return {"rows": []}
    if isinstance(parsed, dict):
        result = dict(parsed)
        result.setdefault("rows", [])
        return result
    if isinstance(parsed, list):
        rows = [item for item in parsed if isinstance(item, dict)]
        result: dict[str, Any] = {"rows": rows}
        for item in rows:
            for key in (
                "location", "page", "page_number", "sheet", "sheet_name", "row_start", "row_end",
                "section_title", "parent_email_subject", "subject", "from", "sender", "date",
                "attachment", "attachment_name", "parent_attachment_name",
            ):
                if key not in result and item.get(key) not in (None, ""):
                    result[key] = item[key]
        return result
    return {"rows": [], "legacy_value": str(parsed)}


def _parse_metadata_value(value: Any) -> Any:
    if value in (None, ""):
        return None
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        try:
            return json.loads(value)
        except Exception:
            return value
    return value
