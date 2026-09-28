from __future__ import annotations
from dataclasses import dataclass,field
from pathlib import Path
from typing import Protocol

@dataclass
class ParsedSection:
    section_type:str; text:str; raw_text:str|None=None; page_number:int|None=None
    sheet_name:str|None=None; row_start:int|None=None; row_end:int|None=None
    extraction_method:str="NATIVE_TEXT"; confidence:float|None=None; structured_data:str|None=None
    ocr_provider:str|None=None; ocr_model_version:str|None=None; ocr_quality_score:float|None=None
    ocr_raw_text:str|None=None; ocr_cleaned_text:str|None=None; ocr_fallback_history:str|None=None
    ocr_state:str|None=None; user_verified_transcription:str|None=None
@dataclass
class ParsedDocument:
    document_id:str; parser_name:str; parser_version:str; sections:list[ParsedSection]
    metadata:dict[str,str]=field(default_factory=dict); warnings:list[str]=field(default_factory=list)
class DocumentParser(Protocol):
    name:str; version:str
    def parse(self,path:Path,document_id:str)->ParsedDocument: ...
def clean_text(text:str)->str:
    return "\n".join(" ".join(line.split()) for line in text.replace("\r\n","\n").replace("\r","\n").split("\n")).strip()
