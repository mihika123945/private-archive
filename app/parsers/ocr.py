from __future__ import annotations
import json
from dataclasses import dataclass,field
from typing import Protocol
import re,string,time
from PIL import Image,ImageEnhance,ImageFilter,ImageOps
@dataclass
class OCRResult:
    text:str; confidence:float|None; engine:str="tesseract"; version:str="1.0"
    quality_score:float|None=None; raw_text:str|None=None; fallback_history:list[dict[str,object]]=field(default_factory=list)
    def __post_init__(self)->None:
        if self.quality_score is None: self.quality_score=quality_score(self.text,self.confidence)
        if self.raw_text is None: self.raw_text=self.text
    @property
    def usable(self)->bool:
        return quality_pass(self.text,self.quality_score)
    @property
    def state(self)->str:
        return classify_ocr_state(self.text,self.quality_score)
class OCRProvider(Protocol):
    name:str; version:str
    def recognize(self,image:Image.Image)->OCRResult: ...
@dataclass(frozen=True)
class PreprocessVariant:
    name:str; image:Image.Image
@dataclass(frozen=True)
class LineBox:
    page:int|None; x:int; y:int; width:int; height:int
    def crop(self,image:Image.Image,pad:int=8)->Image.Image:
        left=max(0,self.x-pad); top=max(0,self.y-pad); right=min(image.width,self.x+self.width+pad); bottom=min(image.height,self.y+self.height+pad)
        return image.crop((left,top,right,bottom))
    def as_dict(self)->dict[str,int|None]:
        return {"page":self.page,"x":self.x,"y":self.y,"width":self.width,"height":self.height}
class LazyOCRProvider:
    def __init__(self,name:str,version:str,factory):
        self.name=name; self.version=version; self._factory=factory; self._provider=None
    def recognize(self,image:Image.Image)->OCRResult:
        if self._provider is None: self._provider=self._factory()
        return self._provider.recognize(image)
def clean_ocr_image(image:Image.Image)->Image.Image:
    gray=ImageOps.grayscale(image)
    gray=ImageOps.autocontrast(gray)
    return gray.filter(ImageFilter.SHARPEN)
def preprocessing_variants(image:Image.Image,max_variants:int=4)->list[PreprocessVariant]:
    gray=ImageOps.grayscale(image)
    variants=[PreprocessVariant("grayscale",gray)]
    contrast=ImageEnhance.Contrast(ImageOps.autocontrast(gray)).enhance(1.8)
    variants.append(PreprocessVariant("contrast",contrast))
    threshold=contrast.point(lambda p:255 if p>175 else 0)
    variants.append(PreprocessVariant("adaptive_threshold",threshold))
    variants.append(PreprocessVariant("denoised_sharpened",contrast.filter(ImageFilter.MedianFilter(3)).filter(ImageFilter.SHARPEN)))
    return variants[:max_variants]
def segment_text_lines(image:Image.Image,page:int|None=None,min_width_ratio:float=0.05,min_height:int=10,max_lines:int=80)->list[LineBox]:
    try:
        import cv2
        import numpy as np
    except Exception:
        return _projection_line_segments(image,page,min_height,max_lines)
    gray=np.array(ImageOps.grayscale(image))
    gray=cv2.GaussianBlur(gray,(3,3),0)
    binary=cv2.threshold(gray,0,255,cv2.THRESH_BINARY_INV+cv2.THRESH_OTSU)[1]
    kernel_w=max(18,image.width//45)
    kernel=cv2.getStructuringElement(cv2.MORPH_RECT,(kernel_w,3))
    merged=cv2.dilate(binary,kernel,iterations=1)
    contours,_=cv2.findContours(merged,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
    boxes=[]
    min_width=max(25,int(image.width*min_width_ratio))
    for contour in contours:
        x,y,w,h=cv2.boundingRect(contour)
        area=w*h
        if w<min_width or h<min_height or area<250: continue
        if h>image.height*0.35 or w>image.width*0.98: continue
        boxes.append(LineBox(page,x,y,w,h))
    boxes=_merge_nearby_line_boxes(sorted(boxes,key=lambda b:(b.y,b.x)),image.width)
    return boxes[:max_lines]
def _projection_line_segments(image:Image.Image,page:int|None,min_height:int,max_lines:int)->list[LineBox]:
    import numpy as np
    gray=np.array(ImageOps.grayscale(image))
    ink=gray<210
    rows=ink.sum(axis=1)
    threshold=max(5,int(image.width*0.01))
    boxes=[]; start=None
    for i,value in enumerate(rows):
        if value>threshold and start is None: start=i
        elif value<=threshold and start is not None:
            if i-start>=min_height:
                cols=ink[start:i].sum(axis=0); active=np.where(cols>0)[0]
                if active.size: boxes.append(LineBox(page,int(active[0]),start,int(active[-1]-active[0]+1),i-start))
            start=None
    return boxes[:max_lines]
def _merge_nearby_line_boxes(boxes:list[LineBox],page_width:int)->list[LineBox]:
    merged=[]
    for box in boxes:
        if not merged:
            merged.append(box); continue
        prev=merged[-1]
        same_line=abs((prev.y+prev.height/2)-(box.y+box.height/2)) <= max(prev.height,box.height)*0.55
        close=box.x <= prev.x+prev.width+page_width*0.08
        if same_line and close:
            x=min(prev.x,box.x); y=min(prev.y,box.y); right=max(prev.x+prev.width,box.x+box.width); bottom=max(prev.y+prev.height,box.y+box.height)
            merged[-1]=LineBox(prev.page,x,y,right-x,bottom-y)
        else:
            merged.append(box)
    return merged
def quality_score(text:str,confidence:float|None)->float:
    stripped=text.strip()
    if not stripped: return 0.0
    alpha=sum(c.isalnum() for c in stripped)/max(1,len(stripped))
    length=min(1.0,len(stripped)/120)
    conf=confidence if confidence is not None else 0.35
    semantic=semantic_quality(text)
    return max(0.0,min(1.0,(0.65*conf+0.25*alpha+0.10*length)*semantic))
def semantic_quality(text:str)->float:
    stripped=text.strip()
    if not stripped: return 0.0
    printable=sum(c in string.printable or c.isspace() for c in stripped)/max(1,len(stripped))
    alpha=sum(c.isalpha() for c in stripped)
    tokens=re.findall(r"[A-Za-z][A-Za-z0-9'-]*",stripped)
    word_like=[token for token in tokens if len(token)>=2]
    unique=set(stripped.lower().replace(" ",""))
    if len(stripped)<12 or alpha<8 or len(tokens)<3: return 0.15
    if len(unique)<=2 or len(set(tokens))<=1: return 0.20
    if printable<0.75: return 0.35
    return min(1.0,0.45+0.15*min(len(tokens),4)+0.20*(len(word_like)/max(1,len(tokens)))+0.20*printable)
def quality_pass(text:str,quality:float|None,min_quality:float=0.55,min_chars:int=30)->bool:
    stripped=text.strip()
    alpha=sum(c.isalpha() for c in stripped)
    tokens=re.findall(r"[A-Za-z][A-Za-z0-9'-]*",stripped)
    return len(stripped)>=min_chars and alpha>=12 and len(tokens)>=4 and semantic_quality(text)>=0.70 and (quality or 0.0)>=min_quality
def classify_ocr_state(text:str,quality:float|None)->str:
    if not text.strip(): return "FAILED"
    if not quality_pass(text,quality):
        return "LOW_CONFIDENCE" if (quality or 0.0)>=0.35 else "NEEDS_REVIEW"
    score=quality or 0.0
    if score>=0.75: return "HIGH_CONFIDENCE"
    if score>=0.55: return "MEDIUM_CONFIDENCE"
    if score>=0.35: return "LOW_CONFIDENCE"
    return "NEEDS_REVIEW"
def serialize_history(history:list[dict[str,object]])->str:
    return json.dumps(history,ensure_ascii=False)
def ocr_fingerprint(ocr)->str:
    providers=getattr(ocr,"providers",None)
    if providers:
        return "|".join(f"{getattr(p,'name','unknown')}:{getattr(p,'version','unknown')}" for p in providers)
    return f"{getattr(ocr,'name','unknown')}:{getattr(ocr,'version','unknown')}"
class TesseractOCR:
    name="tesseract"; version="1.0"
    def recognize(self,image:Image.Image)->OCRResult:
        import pytesseract
        best:OCRResult|None=None
        for config in ("--psm 6","--psm 11","--psm 3"):
            data=pytesseract.image_to_data(clean_ocr_image(image),output_type=pytesseract.Output.DICT,config=config)
            words=[]; confidences=[]
            for word,confidence in zip(data["text"],data["conf"]):
                if word.strip():
                    words.append(word); value=float(confidence)
                    if value>=0: confidences.append(value/100)
            text=" ".join(words); conf=sum(confidences)/len(confidences) if confidences else None; quality=quality_score(text,conf)
            result=OCRResult(text,conf,self.name,self.version,quality,text,[{"provider":self.name,"version":self.version,"config":config,"confidence":conf,"quality_score":quality,"chars":len(text.strip())}])
            if best is None or (result.quality_score or 0)>(best.quality_score or 0): best=result
            if result.usable: break
        return best or OCRResult("",None,self.name,self.version,0.0,"")
class PaddleOCRProvider:
    name="paddleocr"; version="optional"
    def __init__(self)->None:
        try:
            import importlib.metadata as md
            self.version=md.version("paddleocr")
        except Exception:
            self.version="optional"
        from paddleocr import PaddleOCR
        self.model=PaddleOCR(lang="en",use_doc_orientation_classify=False,use_doc_unwarping=False,use_textline_orientation=True)
    def recognize(self,image:Image.Image)->OCRResult:
        import numpy as np
        arr=np.array(clean_ocr_image(image).convert("RGB"))
        try: output=self.model.ocr(arr)
        except TypeError: output=self.model.predict(arr)
        words=[]; confidences=[]
        for page in output or []:
            if isinstance(page,dict):
                texts=page.get("rec_texts") or page.get("text") or []
                scores=page.get("rec_scores") or page.get("scores") or []
                for text,conf in zip(texts,scores):
                    if str(text).strip(): words.append(str(text)); confidences.append(float(conf))
                continue
            for item in page or []:
                if len(item)>=2 and item[1]:
                    text,conf=item[1][0],float(item[1][1])
                    if str(text).strip(): words.append(str(text)); confidences.append(conf)
        text=" ".join(words); conf=sum(confidences)/len(confidences) if confidences else None; quality=quality_score(text,conf)
        return OCRResult(text,conf,self.name,self.version,quality,text,[{"provider":self.name,"version":self.version,"confidence":conf,"quality_score":quality,"chars":len(text.strip())}])
class TrOCROCRProvider:
    name="microsoft-trocr"; version="microsoft/trocr-base-handwritten"
    def __init__(self,model_name:str="microsoft/trocr-base-handwritten")->None:
        from transformers import TrOCRProcessor,VisionEncoderDecoderModel
        self.version=model_name; self.processor=TrOCRProcessor.from_pretrained(model_name,use_fast=False); self.model=VisionEncoderDecoderModel.from_pretrained(model_name)
    def recognize(self,image:Image.Image)->OCRResult:
        pixels=self.processor(images=clean_ocr_image(image).convert("RGB"),return_tensors="pt").pixel_values
        ids=self.model.generate(pixels)
        text=self.processor.batch_decode(ids,skip_special_tokens=True)[0]
        quality=quality_score(text,None)
        return OCRResult(text,None,self.name,self.version,quality,text,[{"provider":self.name,"version":self.version,"confidence":None,"quality_score":quality,"chars":len(text.strip())}])
class TrOCRLineProvider:
    name="microsoft-trocr-line"; version="microsoft/trocr-small-handwritten"
    def __init__(self,model_name:str="microsoft/trocr-small-handwritten")->None:
        from transformers import TrOCRProcessor,VisionEncoderDecoderModel
        self.version=model_name; self.processor=TrOCRProcessor.from_pretrained(model_name,use_fast=False); self.model=VisionEncoderDecoderModel.from_pretrained(model_name)
    def recognize_line(self,image:Image.Image)->OCRResult:
        pixels=self.processor(images=clean_ocr_image(image).convert("RGB"),return_tensors="pt").pixel_values
        ids=self.model.generate(pixels,max_new_tokens=48)
        text=self.processor.batch_decode(ids,skip_special_tokens=True)[0]
        quality=quality_score(text,None)
        return OCRResult(text,None,self.name,self.version,quality,text,[{"provider":self.name,"version":self.version,"confidence":None,"quality_score":quality,"chars":len(text.strip())}])
class HandwritingRecoveryOCR:
    name="handwriting-recovery"; version="1.0"
    def __init__(self,line_provider_factory=None,max_variants:int=3,max_lines:int=50)->None:
        self.line_provider_factory=line_provider_factory or (lambda: TrOCRLineProvider("microsoft/trocr-small-handwritten"))
        self.max_variants=max_variants; self.max_lines=max_lines; self._line_provider=None
    @property
    def line_provider(self):
        if self._line_provider is None: self._line_provider=self.line_provider_factory()
        return self._line_provider
    def recognize(self,image:Image.Image)->OCRResult:
        started=time.perf_counter(); best=None; best_variant=""; best_lines=[]; history=[]
        for variant in preprocessing_variants(image,self.max_variants):
            boxes=segment_text_lines(variant.image,max_lines=self.max_lines)
            history.append({"provider":self.name,"version":self.version,"stage":"segmentation","variant":variant.name,"line_count":len(boxes),"boxes":[b.as_dict() for b in boxes[:25]]})
            if not boxes: continue
            line_results=[]; texts=[]
            for index,box in enumerate(boxes):
                crop=box.crop(variant.image)
                line_started=time.perf_counter()
                try:
                    result=self.line_provider.recognize_line(crop)
                    elapsed=time.perf_counter()-line_started
                    text=result.text.strip()
                    if text: texts.append(text)
                    line_results.append({"line":index+1,"bbox":box.as_dict(),"provider":result.engine,"version":result.version,"variant":variant.name,"text":text,"machine_text":text,"corrected_text":None,"verified_by_user":False,"confidence":result.confidence,"quality_score":result.quality_score,"seconds":elapsed})
                except Exception as error:
                    line_results.append({"line":index+1,"bbox":box.as_dict(),"provider":getattr(self.line_provider,"name","unknown"),"version":getattr(self.line_provider,"version","unknown"),"variant":variant.name,"error":f"{type(error).__name__}: {error}"[:500]})
            text="\n".join(texts)
            q=quality_score(text,None)
            result=OCRResult(text,None,self.name,self.version,q,text,[])
            candidate={"provider":self.name,"version":self.version,"variant":variant.name,"confidence":None,"quality_score":q,"chars":len(text.strip()),"line_count":len(line_results),"seconds":time.perf_counter()-started,"lines":line_results}
            history.append(candidate)
            if best is None or (result.quality_score or 0)>(best.quality_score or 0):
                best=result; best_variant=variant.name; best_lines=line_results
        if best:
            best.fallback_history=list(history)
            best.engine=self.name
            best.version=f"{self.version}:{best_variant}"
            return best
        return OCRResult("",None,self.name,self.version,0.0,"",history)
class OCRPipeline:
    name="ocr-pipeline"; version="1.1"
    def __init__(self,providers:list[OCRProvider]|None=None,min_quality:float=0.55)->None:
        self.providers=providers or [TesseractOCR()]
        self.min_quality=min_quality
    @classmethod
    def with_optional_fallbacks(cls,use_paddle:bool=True,use_trocr:bool=True,min_quality:float=0.55,use_trocr_base:bool=False)->"OCRPipeline":
        providers:list[OCRProvider]=[TesseractOCR()]
        if use_paddle: providers.append(LazyOCRProvider("paddleocr","optional",PaddleOCRProvider))
        if use_trocr:
            providers.append(LazyOCRProvider("handwriting-recovery","trocr-line-small",lambda: HandwritingRecoveryOCR(lambda: TrOCRLineProvider("microsoft/trocr-small-handwritten"))))
        if use_trocr_base:
            providers.append(LazyOCRProvider("handwriting-recovery","trocr-line-base",lambda: HandwritingRecoveryOCR(lambda: TrOCRLineProvider("microsoft/trocr-base-handwritten"))))
        return cls(providers,min_quality)
    def recognize(self,image:Image.Image)->OCRResult:
        best:OCRResult|None=None; history=[]
        for provider in self.providers:
            try:
                result=provider.recognize(image)
            except Exception as error:
                history.append({"provider":provider.name,"version":provider.version,"error":f"{type(error).__name__}: {error}"[:500]})
                continue
            history.extend(result.fallback_history or [{"provider":result.engine,"version":result.version,"confidence":result.confidence,"quality_score":result.quality_score,"chars":len(result.text.strip())}])
            result.fallback_history=list(history)
            if best is None or (result.quality_score or 0)>(best.quality_score or 0): best=result
            if quality_pass(result.text,result.quality_score,self.min_quality): return result
        if best: best.fallback_history=list(history); return best
        return OCRResult("",None,self.name,self.version,0.0,"",history)
