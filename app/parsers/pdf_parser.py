from __future__ import annotations
import io
import re
from pathlib import Path
from PIL import Image
from app.parsers.base import ParsedDocument,ParsedSection,clean_text
from app.parsers.ocr import OCRPipeline,ocr_fingerprint,serialize_history


class PDFPasswordRequiredError(RuntimeError):
    pass


class PDFIncorrectPasswordError(RuntimeError):
    pass


class PDFParser:
    name="pymupdf"; base_version="1.5"
    def __init__(self,ocr=None,min_meaningful_chars:int=30,ocr_dpi:int=300,retry_dpi:int=400,passwords:dict[str,str]|None=None): self.ocr=ocr or OCRPipeline(); self.min_chars=min_meaningful_chars; self.ocr_dpi=ocr_dpi; self.retry_dpi=retry_dpi; self.passwords=passwords or {}
    @property
    def version(self)->str:
        return f"{self.base_version};ocr={ocr_fingerprint(self.ocr)};dpi={self.ocr_dpi}/{self.retry_dpi};min_chars={self.min_chars}"
    @staticmethod
    def usable(text:str,min_chars:int)->bool:
        meaningful=sum(c.isalnum() for c in text); return meaningful>=min_chars and meaningful/max(1,len(text))>=.35
    @staticmethod
    def _line_text(line:dict)->str:
        return "".join(str(span.get("text") or "") for span in line.get("spans",[])).strip()
    @staticmethod
    def _extract_layout_text(page)->str:
        data=page.get_text("dict")
        width=float(page.rect.width or 0)
        blocks=[]
        for block in data.get("blocks",[]):
            if block.get("type")!=0:
                continue
            lines=[PDFParser._line_text(line) for line in block.get("lines",[])]
            text="\n".join(line for line in lines if line)
            if not text.strip():
                continue
            x0,y0,x1,y1=block.get("bbox",(0,0,0,0))
            blocks.append((float(x0),float(y0),float(x1),float(y1),text))
        if not blocks:
            return page.get_text("text")
        mid=width/2 if width else 0
        body=[b for b in blocks if width and (b[2]-b[0])<width*.72]
        left=sum(1 for b in body if ((b[0]+b[2])/2)<mid)
        right=sum(1 for b in body if ((b[0]+b[2])/2)>=mid)
        two_column=left>=2 and right>=2
        if not two_column:
            ordered=sorted(blocks,key=lambda b:(round(b[1],1),round(b[0],1)))
        else:
            def key(block):
                x0,y0,x1,_,_=block
                full_width=width and x0<width*.18 and x1>width*.82
                if full_width:
                    return (0,y0,x0)
                column=0 if ((x0+x1)/2)<mid else 1
                return (1,column,y0,x0)
            ordered=sorted(blocks,key=key)
        return "\n\n".join(block[-1] for block in ordered)
    @staticmethod
    def _clean_pdf_text(text:str)->str:
        normalized=(text or "").replace("\r\n","\n").replace("\r","\n").replace("\u00ad","")
        normalized=re.sub(r"[\u2010-\u2015]", "-", normalized)
        normalized=re.sub(r"(?<=\d)\s*-\n(?=\d)", " - ", normalized)
        normalized=re.sub(r"(?<=[A-Za-z])-\n(?=[a-z])", "", normalized)
        normalized=re.sub(r"(?<=[A-Za-z])\n(?=[a-z,;:])", " ", normalized)
        normalized=re.sub(r"(?<=[a-z,;:])\n(?=[a-z])", " ", normalized)
        normalized=re.sub(r"(?<=[A-Za-z0-9)])\n(?=\()", " ", normalized)
        normalized=re.sub(r"[ \t]+", " ", normalized)
        normalized=re.sub(r"\n{3,}", "\n\n", normalized)
        return clean_text(normalized)
    def parse(self,path:Path,document_id:str)->ParsedDocument:
        import fitz
        sections=[]; warnings=[]
        with fitz.open(path) as pdf:
            if pdf.is_encrypted or pdf.needs_pass:
                password=self.passwords.get(str(path)) or self.passwords.get(path.name)
                if not password:
                    raise PDFPasswordRequiredError("This PDF is password protected.")
                if not pdf.authenticate(password):
                    raise PDFIncorrectPasswordError("Incorrect password. Please try again.")
            for number,page in enumerate(pdf,start=1):
                raw=self._extract_layout_text(page)
                if self.usable(raw,self.min_chars): sections.append(ParsedSection("page",self._clean_pdf_text(raw),raw,page_number=number))
                else:
                    try:
                        best=None
                        for dpi in (self.ocr_dpi,self.retry_dpi):
                            pix=page.get_pixmap(dpi=dpi,alpha=False); image=Image.open(io.BytesIO(pix.tobytes("png"))); result=self.ocr.recognize(image)
                            result.fallback_history.append({"stage":"pdf_render","dpi":dpi,"width":image.width,"height":image.height,"selected":False})
                            if best is None or (result.quality_score or 0)>(best.quality_score or 0): best=result
                            if result.usable: break
                        result=best
                        for item in result.fallback_history:
                            if item.get("stage")=="pdf_render" and item.get("dpi") in (self.ocr_dpi,self.retry_dpi): item["selected"]=item.get("dpi")==next((x.get("dpi") for x in reversed(result.fallback_history) if x.get("stage")=="pdf_render"),self.ocr_dpi)
                        cleaned=clean_text(result.text)
                        if not result.usable: warnings.append(f"Page {number} OCR low quality: provider={result.engine} confidence={result.confidence} quality={result.quality_score} chars={len(cleaned)}")
                        sections.append(ParsedSection("page",cleaned,result.raw_text or result.text,page_number=number,extraction_method="OCR_COMPLETE",confidence=result.confidence,ocr_provider=result.engine,ocr_model_version=result.version,ocr_quality_score=result.quality_score,ocr_raw_text=result.raw_text or result.text,ocr_cleaned_text=cleaned,ocr_fallback_history=serialize_history(result.fallback_history),ocr_state=result.state))
                    except Exception as error:
                        warnings.append(f"Page {number} OCR failed: {type(error).__name__}: {error}"); sections.append(ParsedSection("page","",raw,page_number=number,extraction_method="OCR_REQUIRED",ocr_state="FAILED"))
        return ParsedDocument(document_id,self.name,self.version,sections,warnings=warnings)
