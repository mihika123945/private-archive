from pathlib import Path
from html.parser import HTMLParser
from app.parsers.base import ParsedDocument,ParsedSection,clean_text

class _HTMLTextExtractor(HTMLParser):
    def __init__(self): super().__init__(); self.parts=[]
    def handle_data(self,data): self.parts.append(data)
    def handle_starttag(self,tag,attrs):
        if tag in {"br","p","div","li","tr"}: self.parts.append("\n")
    def text(self): return "\n".join(x.strip() for x in self.parts if x.strip())

class TextParser:
    name="text"; version="1.0"
    def parse(self,path:Path,document_id:str)->ParsedDocument:
        raw=path.read_bytes(); text=None; encoding="utf-8"
        for candidate in ("utf-8-sig","utf-16","cp1252"):
            try: text=raw.decode(candidate); encoding=candidate; break
            except UnicodeDecodeError: continue
        if text is None: text=raw.decode("utf-8",errors="replace"); encoding="utf-8-replace"
        if path.suffix.lower() in {".html",".htm"}:
            extractor=_HTMLTextExtractor(); extractor.feed(text); cleaned=clean_text(extractor.text())
        else:
            cleaned=clean_text(text)
        return ParsedDocument(document_id,self.name,self.version,[ParsedSection("text",cleaned,text)],{"encoding":encoding})
