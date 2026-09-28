from __future__ import annotations

from pathlib import Path

from app.parsers.base import ParsedDocument, ParsedSection, clean_text


class PPTXParser:
    name = "pptx"
    version = "1.0"

    def parse(self, path: Path, document_id: str) -> ParsedDocument:
        try:
            from pptx import Presentation
        except ImportError as error:
            raise RuntimeError("python-pptx is required for PPTX parsing") from error
        presentation = Presentation(str(path))
        sections = []
        for index, slide in enumerate(presentation.slides, start=1):
            lines = []
            for shape in slide.shapes:
                if hasattr(shape, "text") and shape.text:
                    lines.append(shape.text)
                if getattr(shape, "has_table", False):
                    for row in shape.table.rows:
                        lines.append(" | ".join(cell.text for cell in row.cells))
            notes = getattr(slide, "notes_slide", None)
            if notes and notes.notes_text_frame:
                lines.append(notes.notes_text_frame.text)
            text = clean_text("\n".join(lines))
            if text:
                sections.append(ParsedSection("slide", text, page_number=index, extraction_method="PPTX_TEXT"))
        return ParsedDocument(document_id, self.name, self.version, sections)
