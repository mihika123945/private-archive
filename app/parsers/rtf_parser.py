from __future__ import annotations

import re
from pathlib import Path

from app.parsers.base import ParsedDocument, ParsedSection, clean_text


class RTFParser:
    name = "rtf"
    version = "1.0"

    def parse(self, path: Path, document_id: str) -> ParsedDocument:
        raw = path.read_text(encoding="utf-8", errors="replace")
        text = re.sub(r"\\'[0-9a-fA-F]{2}", " ", raw)
        text = re.sub(r"\\[a-zA-Z]+-?\d* ?", " ", text)
        text = re.sub(r"[{}]", " ", text)
        return ParsedDocument(document_id, self.name, self.version, [ParsedSection("rtf", clean_text(text), raw_text=raw, extraction_method="RTF_TEXT")])
