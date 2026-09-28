from __future__ import annotations

from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser
from pathlib import Path

from app.parsers.base import ParsedDocument, ParsedSection, clean_text


class _HTMLTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts = []
    def handle_data(self, data) -> None:
        self.parts.append(data)
    def handle_starttag(self, tag, attrs) -> None:
        if tag in {"br","p","div","li","tr"}:
            self.parts.append("\n")
    def text(self) -> str:
        return "\n".join(x.strip() for x in self.parts if x.strip())


class EMLParser:
    name = "eml"
    version = "1.0"

    def parse(self, path: Path, document_id: str) -> ParsedDocument:
        message = BytesParser(policy=policy.default).parsebytes(path.read_bytes())
        headers = {
            "subject": message.get("subject", ""),
            "sender": message.get("from", ""),
            "recipients": message.get("to", ""),
            "date": message.get("date", ""),
            "message_id": message.get("message-id", ""),
        }
        body_parts = []
        attachments = []
        for part in message.walk():
            if part.is_attachment():
                attachments.append(part.get_filename() or "attachment")
                continue
            ctype = part.get_content_type()
            if ctype == "text/plain":
                body_parts.append(part.get_content())
            elif ctype == "text/html":
                extractor = _HTMLTextExtractor()
                extractor.feed(part.get_content())
                body_parts.append(extractor.text())
        header_text = "\n".join(f"{k}: {v}" for k, v in headers.items() if v)
        if attachments:
            header_text += "\nattachments: " + ", ".join(attachments)
        text = clean_text(header_text + "\n\n" + "\n\n".join(body_parts))
        return ParsedDocument(document_id, self.name, self.version, [ParsedSection("email", text, raw_text=message.as_string(), extraction_method="EMAIL_TEXT")], headers)
