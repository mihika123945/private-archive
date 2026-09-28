from pathlib import Path
from app.parsers.base import ParsedDocument,ParsedSection,clean_text
class DocxParser:
    name="python-docx"; version="1.0"
    def parse(self,path:Path,document_id:str)->ParsedDocument:
        from docx import Document
        doc=Document(path); sections=[]
        for paragraph in doc.paragraphs:
            if paragraph.text.strip(): sections.append(ParsedSection("heading" if paragraph.style.name.startswith("Heading") else "paragraph",clean_text(paragraph.text),paragraph.text))
        for index,table in enumerate(doc.tables,start=1):
            rows=[[cell.text for cell in row.cells] for row in table.rows]; text="\n".join(" | ".join(row) for row in rows); sections.append(ParsedSection("table",clean_text(text),text,row_start=1,row_end=len(rows),structured_data=repr(rows)))
        return ParsedDocument(document_id,self.name,self.version,sections)
