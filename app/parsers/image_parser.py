from pathlib import Path
from PIL import Image
from app.parsers.base import ParsedDocument,ParsedSection,clean_text
from app.parsers.ocr import OCRPipeline,ocr_fingerprint,serialize_history
class ImageParser:
    name="image-ocr"; base_version="1.2"
    def __init__(self,ocr=None,enabled:bool=False): self.ocr=ocr or OCRPipeline(); self.enabled=enabled
    @property
    def version(self)->str:
        return f"{self.base_version};ocr={ocr_fingerprint(self.ocr)}"
    def parse(self,path:Path,document_id:str)->ParsedDocument:
        if not self.enabled: return ParsedDocument(document_id,self.name,self.version,[],warnings=["Image OCR is disabled; enable it explicitly."])
        with Image.open(path) as image: result=self.ocr.recognize(image)
        cleaned=clean_text(result.text); warnings=[]
        if not result.usable: warnings.append(f"Image OCR low quality: provider={result.engine} confidence={result.confidence} quality={result.quality_score} chars={len(cleaned)}")
        return ParsedDocument(document_id,self.name,self.version,[ParsedSection("image",cleaned,result.raw_text or result.text,extraction_method="OCR_COMPLETE",confidence=result.confidence,ocr_provider=result.engine,ocr_model_version=result.version,ocr_quality_score=result.quality_score,ocr_raw_text=result.raw_text or result.text,ocr_cleaned_text=cleaned,ocr_fallback_history=serialize_history(result.fallback_history),ocr_state=result.state)],warnings=warnings)
