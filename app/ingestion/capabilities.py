from __future__ import annotations

from dataclasses import dataclass

SUPPORTED_NOW = "SUPPORTED_NOW"
SUPPORTED_WITH_OCR = "SUPPORTED_WITH_OCR"
SUPPORTED_STRUCTURED = "SUPPORTED_STRUCTURED"
DEFERRED = "DEFERRED"
DEFERRED_MEDIA = "DEFERRED_MEDIA"
UNSUPPORTED = "UNSUPPORTED"


@dataclass(frozen=True)
class FileCapability:
    extension: str
    status: str
    notes: str = ""


CAPABILITIES: dict[str, FileCapability] = {
    ".pdf": FileCapability(".pdf", SUPPORTED_NOW, "Native, scanned, and mixed PDFs handled by parser/OCR quality gate."),
    ".txt": FileCapability(".txt", SUPPORTED_NOW),
    ".md": FileCapability(".md", SUPPORTED_NOW),
    ".html": FileCapability(".html", SUPPORTED_NOW, "Parsed as text/HTML-derived content."),
    ".htm": FileCapability(".htm", SUPPORTED_NOW, "Parsed as text/HTML-derived content."),
    ".docx": FileCapability(".docx", SUPPORTED_NOW),
    ".doc": FileCapability(".doc", DEFERRED, "Legacy Word conversion not implemented."),
    ".rtf": FileCapability(".rtf", SUPPORTED_NOW, "Basic text extraction."),
    ".csv": FileCapability(".csv", SUPPORTED_STRUCTURED),
    ".tsv": FileCapability(".tsv", SUPPORTED_STRUCTURED),
    ".xlsx": FileCapability(".xlsx", SUPPORTED_STRUCTURED),
    ".xls": FileCapability(".xls", SUPPORTED_STRUCTURED),
    ".json": FileCapability(".json", SUPPORTED_STRUCTURED, "Text/JSON support for connector metadata exports."),
    ".xml": FileCapability(".xml", SUPPORTED_NOW, "Text/XML support."),
    ".jpg": FileCapability(".jpg", SUPPORTED_WITH_OCR),
    ".jpeg": FileCapability(".jpeg", SUPPORTED_WITH_OCR),
    ".png": FileCapability(".png", SUPPORTED_WITH_OCR),
    ".tiff": FileCapability(".tiff", SUPPORTED_WITH_OCR),
    ".tif": FileCapability(".tif", SUPPORTED_WITH_OCR),
    ".bmp": FileCapability(".bmp", SUPPORTED_WITH_OCR),
    ".heic": FileCapability(".heic", DEFERRED, "Relevant for iPhone exports; conversion dependency not wired yet."),
    ".heif": FileCapability(".heif", DEFERRED, "Relevant for iPhone exports; conversion dependency not wired yet."),
    ".pptx": FileCapability(".pptx", SUPPORTED_NOW, "Slide text, tables, and speaker notes where available."),
    ".ppt": FileCapability(".ppt", DEFERRED),
    ".eml": FileCapability(".eml", SUPPORTED_NOW, "Message headers, plain/html body, attachment names."),
    ".msg": FileCapability(".msg", DEFERRED),
    ".mbox": FileCapability(".mbox", DEFERRED),
    ".zip": FileCapability(".zip", DEFERRED, "Discovery only; archive extraction requires safety controls."),
    ".7z": FileCapability(".7z", DEFERRED, "Discovery only; archive extraction requires safety controls."),
    ".tar": FileCapability(".tar", DEFERRED, "Discovery only; archive extraction requires safety controls."),
    ".gz": FileCapability(".gz", DEFERRED, "Discovery only; archive extraction requires safety controls."),
    ".mp3": FileCapability(".mp3", DEFERRED_MEDIA),
    ".wav": FileCapability(".wav", DEFERRED_MEDIA),
    ".m4a": FileCapability(".m4a", DEFERRED_MEDIA),
    ".mp4": FileCapability(".mp4", DEFERRED_MEDIA),
    ".mov": FileCapability(".mov", DEFERRED_MEDIA),
    ".avi": FileCapability(".avi", DEFERRED_MEDIA),
    ".pages": FileCapability(".pages", DEFERRED, "Apple Pages native parser not implemented."),
    ".numbers": FileCapability(".numbers", DEFERRED, "Apple Numbers native parser not implemented."),
    ".key": FileCapability(".key", DEFERRED, "Apple Keynote native parser not implemented."),
}


def capability_for(extension: str) -> FileCapability:
    return CAPABILITIES.get(extension.lower(), FileCapability(extension.lower(), UNSUPPORTED))


def support_status(extension: str) -> str:
    status = capability_for(extension).status
    if status in {SUPPORTED_NOW, SUPPORTED_WITH_OCR, SUPPORTED_STRUCTURED}:
        return "SUPPORTED"
    if status in {DEFERRED, DEFERRED_MEDIA}:
        return "DEFERRED"
    return "UNSUPPORTED"
