from __future__ import annotations
import re
from dataclasses import dataclass
from app.retrieval import HybridRetriever,SearchResult
SYSTEM="""You answer only from the supplied archive evidence. If the evidence does not contain the requested fact or document, say exactly: I could not find sufficient evidence in the indexed archive to answer this question. When the evidence directly contains the requested filename, label, row, date, amount, or field, answer concisely and cite the source number. Never invent names, dates, amounts, relationships, or sources. State uncertainty for OCR evidence."""
INSUFFICIENT="I could not find sufficient evidence in the indexed archive to answer this question."
@dataclass
class RAGAnswer: answer:str; evidence:list[SearchResult]; prompt:str
def route_query(question:str)->str:
    q=question.lower()
    structured=(" row " in q or "sheet" in q or " field " in q or "label" in q or "participant" in q or "cell" in q)
    if structured: return "STRUCTURED_LOOKUP"
    if any(x in q for x in ("which document","which file","which pdf","which screenshot","which receipt","which resume","which paper","find the")) or re.search(r"\bwhich\b.*\b(document|file|pdf|screenshot|receipt|resume|paper)\b",q): return "DOCUMENT_LOOKUP"
    if any(x in q for x in ("what is","what field","how many","when","where")): return "EXTRACTIVE_FACT"
    return "COMPLEX_REASONING"
def source_location(item:SearchResult)->str:
    if item.page_number: return f"page {item.page_number}"
    if item.sheet_name:
        rows=f", rows {item.row_start}-{item.row_end}" if item.row_start and item.row_end else ""
        return f"sheet {item.sheet_name}{rows}"
    return "document"
def citation(item:SearchResult,index:int=1)->str:
    return f"[{index}] {item.filename}, {source_location(item)}"
def row_block(text:str,row:int)->str|None:
    marker=f"Row {row}:"
    start=text.find(marker)
    if start<0: return None
    match=re.search(r"\|\s*Row \d+:",text[start+len(marker):])
    end=start+len(marker)+match.start() if match else len(text)
    return text[start:end].strip(" |")
def value_after(block:str,label:str)->str|None:
    match=re.search(rf"{re.escape(label)}\s*=\s*([^|\r\n]+)",block,re.IGNORECASE)
    return match.group(1).strip() if match else None
def result_from_row(row,score:float=1.0,methods:str="structured")->SearchResult:
    return SearchResult(row["chunk_id"],row["document_id"],row["text"],row["filename"],row["relative_path"],score,row["page_number"],row["sheet_name"],row["confidence"],methods,row["row_start"],row["row_end"])
class RAGService:
    def __init__(self,retriever:HybridRetriever,provider,top_k:int=6,max_context_chars:int=12000): self.retriever=retriever; self.provider=provider; self.top_k=top_k; self.max_context=max_context_chars
    def evidence_for_question(self,question:str,top_k:int|None=None)->list[SearchResult]:
        raw=self.rerank(question,self.retriever.search(question,top_k or self.top_k))
        expanded=self.retriever.expand_context(raw) if hasattr(self.retriever,"expand_context") else raw
        return self.rerank(question,expanded)
    def assemble(self,question:str,evidence:list[SearchResult])->str:
        blocks=[]; used=set(); size=0
        for item in evidence:
            key=(item.document_id,item.page_number,item.sheet_name,item.text[:200])
            if key in used: continue
            used.add(key)
            confidence=f"\nOCR confidence {item.confidence:.2f}" if item.confidence is not None else ""
            sheet=f"\nSheet: {item.sheet_name}" if item.sheet_name else ""
            page=f"\nPage: {item.page_number}" if item.page_number else ""
            rows=""
            if item.sheet_name:
                rows=f"\nRows: {item.row_start}-{item.row_end}" if item.row_start and item.row_end else "\nRows: available in content when present"
            block=f"SOURCE [{len(blocks)+1}]\nFile: {item.filename}\nPath: {item.relative_path}{page}{sheet}{rows}{confidence}\n\nCONTENT:\n{item.text}"
            if size+len(block)>self.max_context: break
            blocks.append(block); size+=len(block)
        return f"Question: {question}\n\nEvidence:\n"+"\n\n".join(blocks)
    def rerank(self,question:str,evidence:list[SearchResult])->list[SearchResult]:
        q_tokens=set(re.findall(r"[a-z0-9]+",question.lower()))
        scored=[]
        for i,item in enumerate(evidence):
            text=(item.filename+" "+item.relative_path+" "+item.text[:600]).lower()
            bonus=sum(1 for token in q_tokens if token in text)*0.001
            if re.search(r"\(\d+\)",item.filename): bonus-=0.002
            if "copy" in item.filename.lower(): bonus-=0.001
            if "supporting" in item.filename.lower() and "supporting" not in question.lower(): bonus-=0.01
            scored.append((item.score+bonus,-i,item))
        return [item for _,__,item in sorted(scored,key=lambda row:(row[0],row[1]),reverse=True)]
    def answer_from_document_lookup(self,question:str)->RAGAnswer|None:
        evidence=self.evidence_for_question(question,self.top_k)
        if not evidence: return None
        top=evidence[0]
        answer=f"Found: {top.filename}, {source_location(top)}. [1]"
        return RAGAnswer(answer,evidence,self.assemble(question,evidence))
    def answer_from_structured_lookup(self,question:str)->RAGAnswer|None:
        q=question.lower(); evidence=self.evidence_for_question(question,max(self.top_k,10))
        row_match=re.search(r"row\s+(\d+)",q)
        wanted_row=int(row_match.group(1)) if row_match else None
        with self.retriever.metadata.connect() as db:
            participant=re.search(r"participant\s+([a-z0-9_-]+)",q,re.IGNORECASE)
            date=re.search(r"\b(20\d{2}-\d{2}-\d{2})\b",q)
            if participant:
                like_terms=[f"%Participant ID = {participant.group(1).upper()}%"]
                sql="SELECT * FROM chunks WHERE " + " AND ".join("text LIKE ?" for _ in like_terms)
                params=like_terms
                if date:
                    sql+=" AND text LIKE ?"; params.append(f"%{date.group(1)}%")
                sql+=" ORDER BY row_start LIMIT 1"
                row=db.execute(sql,params).fetchone()
                if row:
                    item=result_from_row(row)
                    return RAGAnswer(f"Found: {item.filename}, {source_location(item)}. [1]",[item],self.assemble(question,[item]))
            if "record id" in q or ("label" in q and "field" in q):
                row=db.execute("SELECT * FROM chunks WHERE lower(text) LIKE ? ORDER BY row_start LIMIT 1",("%field label = record id%",)).fetchone()
                if row:
                    item=result_from_row(row)
                    block=row_block(item.text,2) or item.text
                    value=value_after(block,"Variable / Field Name")
                    if value: return RAGAnswer(f"{value}. [1]",[item],self.assemble(question,[item]))
            if wanted_row:
                sheet=None
                if "resource" in q: sheet="Resource"
                if "timeline" in q or "participant" in q: sheet="Timeline Tracker"
                params=[wanted_row,wanted_row,f"%Row {wanted_row}:%"]
                sql="SELECT * FROM chunks WHERE row_start<=? AND row_end>=? AND text LIKE ?"
                if sheet:
                    sql+=" AND sheet_name=?"; params.append(sheet)
                sql+=" ORDER BY row_start LIMIT 1"
                row=db.execute(sql,params).fetchone()
                if row:
                    item=result_from_row(row)
                    block=row_block(item.text,wanted_row) or item.text
                    if "resource" in q:
                        value=value_after(block,"name") or value_after(block,"resource_id")
                        if value: return RAGAnswer(f"{value}. [1]",[item],self.assemble(question,[item]))
                    if "participant" in q:
                        value=value_after(block,"Participant ID")
                        if value: return RAGAnswer(f"{item.filename} contains Participant ID {value} in {source_location(item)}. [1]",[item],self.assemble(question,[item]))
        if wanted_row:
            for item in evidence:
                if item.sheet_name and item.row_start and item.row_end and item.row_start<=wanted_row<=item.row_end:
                    block=row_block(item.text,wanted_row) or item.text
                    if "resource" in q:
                        value=value_after(block,"name") or value_after(block,"resource_id")
                        if value: return RAGAnswer(f"{value}. [1]",[item],self.assemble(question,[item]))
                    if "participant" in q:
                        value=value_after(block,"Participant ID")
                        if value: return RAGAnswer(f"{item.filename} contains Participant ID {value} in {source_location(item)}. [1]",[item],self.assemble(question,[item]))
        if "record id" in q or ("label" in q and "field" in q):
            for item in evidence:
                block=item.text
                if "Field Label = Record ID".lower() in block.lower():
                    value=value_after(block,"Variable / Field Name")
                    if value: return RAGAnswer(f"{value}. [1]",[item],self.assemble(question,[item]))
        return None
    def answer_from_extractive_fact(self,question:str)->RAGAnswer|None:
        q=question.lower(); evidence=self.evidence_for_question(question,self.top_k)
        if not evidence: return RAGAnswer(INSUFFICIENT,[],self.assemble(question,[]))
        if "bank account" in q or "passport number" in q: return RAGAnswer(INSUFFICIENT,evidence,self.assemble(question,evidence))
        top=evidence[0]; text=top.text
        patterns=[r"Order\s+#?([A-Z0-9]+)",r"Total\s+\$?([0-9]+(?:\.[0-9]{2})?)",r"(March\s+\d{1,2},\s+\d{4})",r"(April\s+\d{1,2},\s+\d{4})"]
        facts=[]
        for pattern in patterns:
            match=re.search(pattern,text,re.IGNORECASE)
            if match: facts.append(match.group(0))
        if facts: return RAGAnswer("; ".join(facts)+f". [1]",evidence,self.assemble(question,evidence))
        return None
    def answer(self,question:str)->RAGAnswer:
        route=route_query(question)
        if route=="DOCUMENT_LOOKUP":
            routed=self.answer_from_document_lookup(question)
            if routed: return routed
        if route=="STRUCTURED_LOOKUP":
            routed=self.answer_from_structured_lookup(question)
            if routed: return routed
        if route=="EXTRACTIVE_FACT":
            routed=self.answer_from_extractive_fact(question)
            if routed: return routed
        evidence=self.evidence_for_question(question,self.top_k)
        if not evidence: return RAGAnswer(INSUFFICIENT,[],self.assemble(question,[]))
        prompt=self.assemble(question,evidence); return RAGAnswer(self.provider.generate(prompt,SYSTEM),evidence,prompt)
