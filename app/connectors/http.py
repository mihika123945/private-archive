from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


class BearerAPI:
    def __init__(self, token_provider, base_url: str, timeout: int = 30, retries: int = 3) -> None:
        self.token_provider = token_provider
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.retries = retries
        self.last_status_code: int | None = None

    def request(self, method: str, path: str, params: dict[str, Any] | None = None, body: bytes | None = None) -> Any:
        query = "?" + urllib.parse.urlencode(params or {}, doseq=True) if params else ""
        url = self.base_url + path + query
        headers = {"Authorization": f"Bearer {self.token_provider()}"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=body, headers=headers, method=method)
        for attempt in range(self.retries):
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    self.last_status_code = response.status
                    raw = response.read()
                    ctype = response.headers.get("content-type", "")
                    if "application/json" in ctype:
                        return json.loads(raw.decode("utf-8"))
                    return raw
            except urllib.error.HTTPError as error:
                if error.code in {429, 500, 502, 503, 504} and attempt < self.retries - 1:
                    time.sleep(2 ** attempt)
                    continue
                raise

    def download(self, path: str, params: dict[str, Any] | None = None) -> bytes:
        result = self.request("GET", path, params)
        return result if isinstance(result, bytes) else json.dumps(result).encode("utf-8")
