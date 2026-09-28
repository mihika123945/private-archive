from __future__ import annotations
import csv,json
from pathlib import Path
from app.parsers.base import ParsedDocument,ParsedSection
class SpreadsheetParser:
    name="spreadsheet"; version="1.0"; row_group_size=100
    def parse(self,path:Path,document_id:str)->ParsedDocument:
        if path.suffix.lower() in {".csv",".tsv"}:
            dialect="excel-tab" if path.suffix.lower()==".tsv" else "excel"
            with path.open("r",encoding="utf-8-sig",errors="replace",newline="") as f: rows=list(csv.reader(f,dialect=dialect))
            sheets={path.stem:rows}
        elif path.suffix.lower()==".xlsx":
            import openpyxl
            workbook=openpyxl.load_workbook(path,read_only=True,data_only=True); sheets={sheet.title:[[cell for cell in row] for row in sheet.iter_rows(values_only=True)] for sheet in workbook.worksheets}; workbook.close()
        else:
            import pandas as pd
            frames=pd.read_excel(path,sheet_name=None,header=None)
            sheets={name:frame.where(frame.notna(),None).values.tolist() for name,frame in frames.items()}
        sections=[]
        for sheet,rows in sheets.items():
            if not rows: continue
            header=[str(x) if x is not None else f"Column {i+1}" for i,x in enumerate(rows[0])]
            for start in range(1,len(rows),self.row_group_size):
                group=rows[start:start+self.row_group_size]; lines=[]; structured=[]
                for offset,row in enumerate(group,start=start+1):
                    values={header[i]:value for i,value in enumerate(row) if i<len(header) and value not in (None,"")}
                    if values: lines.append(f"Sheet: {sheet}\nRow {offset}:\n"+"\n".join(f"{k} = {v}" for k,v in values.items())); structured.append(values)
                if lines: sections.append(ParsedSection("spreadsheet_rows","\n\n".join(lines),sheet_name=sheet,row_start=start+1,row_end=start+len(group),structured_data=json.dumps(structured,default=str,ensure_ascii=False)))
        return ParsedDocument(document_id,self.name,self.version,sections)
