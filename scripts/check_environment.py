from __future__ import annotations

import importlib.util
import json
import socket
import sys
from pathlib import Path
from shutil import which

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.runtime import get_runtime_paths


REQUIRED_PACKAGES = ["streamlit", "fitz", "docx", "pptx", "pandas", "openpyxl", "PIL", "numpy", "faiss"]


def check_environment() -> dict:
    runtime = get_runtime_paths()
    runtime.ensure()
    return {
        "python": "PASS" if sys.version_info >= (3, 11) else "FAIL",
        "pip": "PASS" if importlib.util.find_spec("pip") else "FAIL",
        "venv": "PASS" if importlib.util.find_spec("venv") else "FAIL",
        "packages": {name: ("PASS" if importlib.util.find_spec(name) else "FAIL") for name in REQUIRED_PACKAGES},
        "tesseract": "PASS" if which("tesseract") else "WARN",
        "runtime_writable": _writable(runtime.app_data_dir),
        "sqlite": "PASS" if importlib.util.find_spec("sqlite3") else "FAIL",
        "keyring": "PASS" if importlib.util.find_spec("keyring") else "WARN",
        "local_bridge_port": _port_status("127.0.0.1", 8765),
        "runtime_dir": str(runtime.app_data_dir),
    }


def _writable(path: Path) -> str:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".write-test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return "PASS"
    except Exception:
        return "FAIL"


def _port_status(host: str, port: int) -> str:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        result = sock.connect_ex((host, port))
    finally:
        sock.close()
    return "PASS" if result != 0 else "WARN"


def main() -> int:
    result = check_environment()
    print(json.dumps(result, indent=2))
    failed = "FAIL" in json.dumps(result)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
