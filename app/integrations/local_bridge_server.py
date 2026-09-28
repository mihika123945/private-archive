from __future__ import annotations

import json
import socket
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from app.database import MetadataRepository
from app.services import ArchiveSearchService


BRIDGE_HOST = "127.0.0.1"
DEFAULT_BRIDGE_PORT = 8765
MAX_REQUEST_BYTES = 64 * 1024
_runtime: "LocalBridgeRuntime | None" = None


@dataclass
class LocalBridgeRuntime:
    host: str
    port: int
    status: str
    message: str
    startup_seconds: float
    retrieval_init_seconds: float
    reused_existing: bool = False
    server: ThreadingHTTPServer | None = None
    thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "host": self.host,
            "port": self.port,
            "base_url": self.base_url,
            "status": self.status,
            "message": self.message,
            "startup_seconds": self.startup_seconds,
            "retrieval_init_seconds": self.retrieval_init_seconds,
            "reused_existing": self.reused_existing,
            "localhost_only": self.host == BRIDGE_HOST,
            "read_only": True,
            "external_network_exposure": False,
            "max_request_bytes": MAX_REQUEST_BYTES,
        }


def ensure_local_bridge(repository: MetadataRepository, provider, preferred_port: int = DEFAULT_BRIDGE_PORT) -> LocalBridgeRuntime:
    global _runtime
    if _runtime and _runtime.thread and _runtime.thread.is_alive():
        return _runtime
    for port in range(preferred_port, preferred_port + 10):
        existing = ping_bridge(port=port, timeout=0.2)
        if existing:
            _runtime = LocalBridgeRuntime(BRIDGE_HOST, port, "READY", "Using an existing local Private Archive bridge.", 0.0, 0.0, True)
            return _runtime
    start = time.perf_counter()
    init_start = time.perf_counter()
    service = ArchiveSearchService(repository, provider)
    init_seconds = time.perf_counter() - init_start
    handler = _handler_for_service(service)
    last_error = ""
    for port in range(preferred_port, preferred_port + 10):
        try:
            server = ThreadingHTTPServer((BRIDGE_HOST, port), handler)
        except OSError as error:
            last_error = str(error)
            continue
        thread = threading.Thread(target=server.serve_forever, name="private-archive-bridge", daemon=True)
        thread.start()
        _runtime = LocalBridgeRuntime(
            BRIDGE_HOST,
            port,
            "READY",
            "Your local archive bridge is running.",
            time.perf_counter() - start,
            init_seconds,
            False,
            server,
            thread,
        )
        return _runtime
    return LocalBridgeRuntime(BRIDGE_HOST, preferred_port, "ERROR", f"Could not start local bridge: {last_error}", time.perf_counter() - start, init_seconds)


def ping_bridge(base_url: str | None = None, port: int | None = None, timeout: float = 1.0) -> dict[str, Any] | None:
    url = (base_url or f"http://{BRIDGE_HOST}:{port or DEFAULT_BRIDGE_PORT}").rstrip("/") + "/health"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            if response.status != 200:
                return None
            payload = json.loads(response.read().decode("utf-8"))
    except Exception:
        return None
    return payload if payload.get("service") == "private-archive-bridge" else None


def request_bridge(path: str, payload: dict[str, Any] | None = None, base_url: str | None = None, timeout: float = 30.0) -> dict[str, Any]:
    base = (base_url or f"http://{BRIDGE_HOST}:{DEFAULT_BRIDGE_PORT}").rstrip("/")
    url = base + path
    if payload is None:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        try:
            details = json.loads(error.read().decode("utf-8"))
        except Exception:
            details = {"error": error.reason}
        raise RuntimeError(details.get("error") or error.reason) from error
    except OSError as error:
        raise RuntimeError(str(error)) from error


def discover_bridge_url(timeout: float = 0.2) -> str | None:
    for port in range(DEFAULT_BRIDGE_PORT, DEFAULT_BRIDGE_PORT + 10):
        if ping_bridge(port=port, timeout=timeout):
            return f"http://{BRIDGE_HOST}:{port}"
    return None


def _handler_for_service(service: ArchiveSearchService):
    class LocalBridgeHandler(BaseHTTPRequestHandler):
        server_version = "PrivateArchiveBridge/1.0"

        def log_message(self, format: str, *args: Any) -> None:
            return None

        def do_GET(self) -> None:
            if self.path != "/health":
                self._send({"error": "Not found."}, 404)
                return
            details = service.health_check()
            self._send(
                {
                    "service": "private-archive-bridge",
                    "status": "READY" if details.get("index_available") else "NOT_CONFIGURED",
                    "host": BRIDGE_HOST,
                    "read_only": True,
                    "localhost_only": True,
                    "external_network_exposure": False,
                    "details": details,
                }
            )

        def do_POST(self) -> None:
            if self.path not in {"/search", "/ask"}:
                self._send({"error": "Not found."}, 404)
                return
            payload = self._read_json()
            if payload is None:
                return
            query = str(payload.get("query") or "").strip()
            limit = int(payload.get("limit") or 5)
            if not query:
                self._send({"error": "Query is required."}, 400)
                return
            if self.path == "/search":
                self._send(service.search_archive(query, limit))
                return
            answer = service.ask_local(query, limit)
            evidence = [service._evidence(answer.primary.result, query, answer.answer).to_dict()] if answer.primary else []
            self._send({"query": query, "answer": answer.answer, "status": answer.status, "evidence": evidence})

        def _read_json(self) -> dict[str, Any] | None:
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._send({"error": "Invalid request length."}, 400)
                return None
            if length > MAX_REQUEST_BYTES:
                self._send({"error": "Request too large."}, 413)
                return None
            try:
                raw = self.rfile.read(length)
                return json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:
                self._send({"error": "Invalid JSON."}, 400)
                return None

        def _send(self, payload: dict[str, Any], status: int = 200) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return LocalBridgeHandler


def bridge_port_is_local_only(port: int) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        return sock.connect_ex((BRIDGE_HOST, port)) in (0, 10061, 111)
    finally:
        sock.close()
