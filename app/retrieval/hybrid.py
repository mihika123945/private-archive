from __future__ import annotations
import json,re,time
from dataclasses import dataclass,field,replace
import faiss,numpy as np
from app.database import KnowledgeRepository,MetadataRepository
@dataclass
class SearchResult:
    chunk_id:str; document_id:str; text:str; filename:str; relative_path:str; score:float
    page_number:int|None=None; sheet_name:str|None=None; confidence:float|None=None; methods:str=""
    row_start:int|None=None; row_end:int|None=None; section_type:str|None=None; structured_data:str|None=None
@dataclass
class RetrievalStats:
    bm25_seconds:float=0.0; embedding_load_seconds:float=0.0; query_embedding_seconds:float=0.0
    faiss_load_time:float=0.0; faiss_build_count:int=0; faiss_search_time:float=0.0
    hybrid_fusion_seconds:float=0.0; row_load_seconds:float=0.0; total_seconds:float=0.0
class HybridRetriever:
    def __init__(self,metadata:MetadataRepository,provider):
        self.metadata=metadata; self.provider=provider; KnowledgeRepository(metadata).initialize()
        self._faiss_index=None; self._faiss_rows=[]; self._faiss_signature=None
        self.faiss_build_count=0; self.faiss_load_time=0.0; self.last_stats=RetrievalStats()
    def _rows(self,ids:list[str],cloud_allowed_only:bool=False):
        if not ids:return {}
        privacy=" AND c.privacy_level='CLOUD_ALLOWED'" if cloud_allowed_only else ""
        with self.metadata.connect() as db: return {r["chunk_id"]:r for r in db.execute(f"""SELECT c.*,s.section_type,s.structured_data,src.connector_type,src.metadata_json
            FROM chunks c LEFT JOIN document_sources src ON src.source_id=(SELECT source_id FROM document_sources WHERE document_id=c.document_id AND availability_status='AVAILABLE' ORDER BY absolute_path LIMIT 1)
            LEFT JOIN document_sections s ON s.section_id=c.section_id
            WHERE c.chunk_id IN ({','.join('?' for _ in ids)}){privacy}""",ids)}
    def _embedding_signature(self,db):
        return db.execute("SELECT count(*) n, max(created_at) latest FROM embeddings WHERE model_name=? AND model_version=?",(self.provider.name,self.provider.version)).fetchone()
    def _ensure_faiss(self,db)->tuple[object,list]:
        tick=time.perf_counter(); signature=self._embedding_signature(db); current=(signature["n"],signature["latest"])
        if self._faiss_index is not None and self._faiss_signature==current:
            self.faiss_load_time=0.0; return self._faiss_index,self._faiss_rows
        embeddings=db.execute("SELECT chunk_id,dimension,vector FROM embeddings WHERE model_name=? AND model_version=?",(self.provider.name,self.provider.version)).fetchall()
        if not embeddings:
            self._faiss_index=None; self._faiss_rows=[]; self._faiss_signature=current; self.faiss_load_time=time.perf_counter()-tick; return None,[]
        matrix=np.vstack([np.frombuffer(r["vector"],dtype="float32") for r in embeddings])
        index=faiss.IndexFlatIP(matrix.shape[1]); index.add(matrix)
        self._faiss_index=index; self._faiss_rows=embeddings; self._faiss_signature=current
        self.faiss_build_count+=1; self.faiss_load_time=time.perf_counter()-tick
        return index,embeddings
    def search(self,query:str,top_k:int=10,path_filter:str|None=None,cloud_allowed_only:bool=False)->list[SearchResult]:
        total=time.perf_counter(); normalized=" ".join(query.split()); ranks={}; methods={}
        stats=RetrievalStats(faiss_build_count=self.faiss_build_count)
        with self.metadata.connect() as db:
            tick=time.perf_counter()
            tokens=re.findall(r"\w+",normalized); fts=" OR ".join(f'"{t}"' for t in tokens)
            keyword=db.execute("SELECT f.chunk_id FROM chunks_fts f JOIN chunks c USING(chunk_id) WHERE chunks_fts MATCH ? "+("AND c.privacy_level='CLOUD_ALLOWED' " if cloud_allowed_only else "")+"ORDER BY bm25(chunks_fts) LIMIT ?",(fts,max(top_k*3,20))).fetchall() if fts else []
            stats.bm25_seconds=time.perf_counter()-tick
            index,embeddings=self._ensure_faiss(db); stats.faiss_load_time=self.faiss_load_time
        for rank,row in enumerate(keyword,1): ranks[row["chunk_id"]]=ranks.get(row["chunk_id"],0)+1/(60+rank); methods[row["chunk_id"]]="keyword"
        if embeddings and index is not None:
            tick=time.perf_counter(); q=self.provider.encode([normalized]); stats.query_embedding_seconds=time.perf_counter()-tick
            tick=time.perf_counter(); _,indices=index.search(q,min(len(embeddings),max(top_k*3,20))); stats.faiss_search_time=time.perf_counter()-tick
            tick=time.perf_counter()
            for rank,index_value in enumerate(indices[0],1):
                cid=embeddings[int(index_value)]["chunk_id"]; ranks[cid]=ranks.get(cid,0)+1/(60+rank); methods[cid]=methods.get(cid,"")+"+vector"
            stats.hybrid_fusion_seconds+=time.perf_counter()-tick
        tick=time.perf_counter(); data=self._rows(list(ranks),cloud_allowed_only); stats.row_load_seconds=time.perf_counter()-tick
        tick=time.perf_counter(); results=[]
        adjusted={cid:_adjusted_score(score,data.get(cid),normalized) for cid,score in ranks.items()}
        for cid,score in sorted(adjusted.items(),key=lambda x:x[1],reverse=True):
            if cid not in data: continue
            r=data[cid]
            if path_filter and path_filter.lower() not in r["relative_path"].lower(): continue
            results.append(SearchResult(cid,r["document_id"],r["text"],r["filename"],r["relative_path"],score,r["page_number"],r["sheet_name"],r["confidence"],methods[cid].strip("+"),r["row_start"],r["row_end"],r["section_type"],r["structured_data"]))
        stats.hybrid_fusion_seconds+=time.perf_counter()-tick; stats.faiss_build_count=self.faiss_build_count; stats.total_seconds=time.perf_counter()-total; self.last_stats=stats
        return results[:top_k]
    def expand_context(self,results:list[SearchResult],max_chars_per_result:int=2400)->list[SearchResult]:
        expanded=[]
        with self.metadata.connect() as db:
            for result in results:
                row=db.execute("""SELECT c.chunk_id,c.document_id,c.section_id,c.chunk_index,c.text,s.section_index,s.section_type
                    FROM chunks c LEFT JOIN document_sections s ON s.section_id=c.section_id
                    WHERE c.chunk_id=?""",(result.chunk_id,)).fetchone()
                if not row:
                    expanded.append(result); continue
                parts=[]; seen=set()
                previous_headings=db.execute("""SELECT cleaned_text FROM document_sections
                    WHERE document_id=? AND section_index<? AND lower(section_type)='heading'
                    ORDER BY section_index DESC LIMIT 3""",(row["document_id"],row["section_index"] or 0)).fetchall()
                for heading in previous_headings[::-1]:
                    text=str(heading["cleaned_text"] or "").strip()
                    if text and text not in seen:
                        parts.append(text); seen.add(text)
                is_thin=_is_heading_only(row["text"]) or str(row["section_type"] or "").lower()=="heading"
                if is_thin:
                    neighbors=db.execute("""SELECT c.chunk_id,c.text FROM chunks c
                        LEFT JOIN document_sections s ON s.section_id=c.section_id
                        WHERE c.document_id=? AND s.section_index BETWEEN ? AND ?
                        ORDER BY s.section_index,c.chunk_index LIMIT 6""",(row["document_id"],row["section_index"] or 0,(row["section_index"] or 0)+2)).fetchall()
                else:
                    neighbors=db.execute("""SELECT chunk_id,text FROM chunks
                        WHERE document_id=? AND section_id=? AND chunk_index BETWEEN ? AND ?
                        ORDER BY chunk_index LIMIT 3""",(row["document_id"],row["section_id"],max(0,int(row["chunk_index"])-1),int(row["chunk_index"])+1)).fetchall()
                for neighbor in neighbors:
                    text=str(neighbor["text"] or "").strip()
                    if text and text not in seen:
                        parts.append(text); seen.add(text)
                text="\n\n".join(parts).strip() or result.text
                if len(text)>max_chars_per_result:
                    text=text[:max_chars_per_result].rsplit(" ",1)[0].strip()
                expanded.append(replace(result,text=text))
        return expanded


def _adjusted_score(score:float,row,query:str)->float:
    if not row:
        return score
    adjusted=score
    query_terms=_terms(query)
    text_terms=_terms(" ".join(str(row[k] or "") for k in ("filename","relative_path","text") if k in row.keys()))
    if query_terms:
        coverage=len(query_terms & text_terms)/len(query_terms)
        adjusted*=1.0+min(0.28,coverage*0.18)
    if _is_heading_only(str(row["text"] or "")):
        adjusted*=0.82
    if row["connector_type"]!="gmail":
        return adjusted
    try:
        metadata=json.loads(row["metadata_json"] or "{}")
    except Exception:
        metadata={}
    subject=str(metadata.get("subject") or row["filename"] or "")
    query_terms=_terms(query)
    chunk_terms=_terms(row["text"])
    subject_terms=_terms(subject)
    if not query_terms:
        return score
    chunk_overlap=len(query_terms & chunk_terms)/len(query_terms)
    subject_overlap=len(query_terms & subject_terms)/len(query_terms)
    consistency=len(subject_terms & chunk_terms)/max(1,len(subject_terms)) if subject_terms else 0
    section_relevance=float(row["confidence"] or 0)
    multiplier=1.0 + min(0.35,0.16*chunk_overlap + 0.10*subject_overlap*consistency + 0.09*section_relevance)
    if subject_overlap and chunk_overlap < 0.34:
        multiplier*=0.88
    return adjusted*multiplier


def _is_heading_only(text:str)->bool:
    stripped=" ".join(text.split())
    if not stripped:
        return True
    if len(stripped)>120:
        return False
    if re.search(r"[.!?]\s*$",stripped):
        return False
    return len(_terms(stripped))<=8


def _terms(text:str)->set[str]:
    stop={"the","and","for","your","with","from","that","this","about","tell","role"}
    return {t.lower() for t in re.findall(r"[A-Za-z][A-Za-z0-9]+",text) if len(t)>2 and t.lower() not in stop}
