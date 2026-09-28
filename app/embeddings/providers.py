from __future__ import annotations
import hashlib,re
import numpy as np
class HashEmbeddingProvider:
    """Deterministic offline fallback/test embedder; not the recommended production model."""
    name="local-hash-embedding"; version="1.0"; dimension=384
    def encode(self,texts:list[str])->np.ndarray:
        result=np.zeros((len(texts),self.dimension),dtype="float32")
        for row,text in enumerate(texts):
            for token in re.findall(r"\w+",text.lower()): result[row,int.from_bytes(hashlib.blake2b(token.encode(),digest_size=8).digest(),"big")%self.dimension]+=1
        norms=np.linalg.norm(result,axis=1,keepdims=True); return result/np.maximum(norms,1e-12)
class SentenceTransformerProvider:
    name="sentence-transformers/all-MiniLM-L6-v2"; version="1.0"
    def __init__(self,model_name:str|None=None):
        from sentence_transformers import SentenceTransformer
        self.name=model_name or self.name; self.model=SentenceTransformer(self.name)
        dimension=getattr(self.model,"get_embedding_dimension",None)
        self.dimension=dimension() if callable(dimension) else self.model.get_sentence_embedding_dimension()
    def encode(self,texts:list[str])->np.ndarray: return self.model.encode(texts,convert_to_numpy=True,normalize_embeddings=True,show_progress_bar=False).astype("float32")
