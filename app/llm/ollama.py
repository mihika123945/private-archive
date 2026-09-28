from __future__ import annotations
import json,urllib.error,urllib.request
class OllamaProvider:
    def __init__(self,model_name:str="llama3.2:3b",base_url:str="http://127.0.0.1:11434",temperature:float=0.0,timeout:int=120,keep_alive:str="10m"): self.model_name=model_name; self.base_url=base_url.rstrip("/"); self.temperature=temperature; self.timeout=timeout; self.keep_alive=keep_alive
    def _request(self,path:str,payload:dict|None=None):
        request=urllib.request.Request(self.base_url+path,data=json.dumps(payload).encode() if payload else None,headers={"Content-Type":"application/json"});
        with urllib.request.urlopen(request,timeout=self.timeout) as response: return json.loads(response.read())
    def health_check(self)->tuple[bool,str]:
        try:
            models=self._request("/api/tags").get("models",[]); names={m["name"] for m in models}
            return (True,"Ollama is ready") if self.model_name in names else (False,f"Ollama is running, but {self.model_name} is unavailable. Run: ollama pull {self.model_name}")
        except (OSError,urllib.error.URLError,ValueError) as error: return False,f"Ollama is unavailable at {self.base_url}. Start it with 'ollama serve'. ({error})"
    def generate_raw(self,prompt:str,system:str)->dict:
        return self._request("/api/generate",{"model":self.model_name,"prompt":prompt,"system":system,"stream":False,"keep_alive":self.keep_alive,"options":{"temperature":self.temperature}})
    def generate(self,prompt:str,system:str)->str:
        return str(self.generate_raw(prompt,system)["response"])
