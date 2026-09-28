from pathlib import Path
from app.parsers.docx_parser import DocxParser
from app.parsers.email_body_parser import EmailBodyParser
from app.parsers.image_parser import ImageParser
from app.parsers.pdf_parser import PDFParser
from app.parsers.pptx_parser import PPTXParser
from app.parsers.eml_parser import EMLParser
from app.parsers.rtf_parser import RTFParser
from app.parsers.spreadsheet_parser import SpreadsheetParser
from app.parsers.text_parser import TextParser
from app.parsers.ocr import OCRPipeline
class ParserRegistry:
    def __init__(self,image_ocr:bool=False,ocr=None,pdf_passwords:dict[str,str]|None=None):
        ocr=ocr or OCRPipeline.with_optional_fallbacks(use_paddle=True,use_trocr=True)
        self.parsers={".txt":TextParser(),".md":TextParser(),".html":TextParser(),".htm":TextParser(),".json":TextParser(),".xml":TextParser(),".rtf":RTFParser(),".eml":EMLParser(),".pptx":PPTXParser(),".pdf":PDFParser(ocr,passwords=pdf_passwords),".docx":DocxParser(),".csv":SpreadsheetParser(),".tsv":SpreadsheetParser(),".xlsx":SpreadsheetParser(),".xls":SpreadsheetParser()}
        image=ImageParser(ocr,image_ocr)
        for ext in (".jpg",".jpeg",".png",".tiff",".bmp"): self.parsers[ext]=image
    def get(self,path:Path):
        if path.suffix.lower() in {".html",".htm"} and self._is_email_body(path):
            return EmailBodyParser()
        parser=self.parsers.get(path.suffix.lower())
        if parser is None: raise ValueError(f"No parser for {path.suffix}")
        return parser
    @staticmethod
    def _is_email_body(path:Path)->bool:
        text=str(path).lower().replace("\\","/")
        return "/connector-cache/gmail/" in text or "/connector-cache/outlook/" in text
