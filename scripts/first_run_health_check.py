from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import Settings
from app.connectors.dropbox_config import load_dropbox_oauth_config
from app.connectors.google_config import google_setting
from app.connectors.outlook_config import load_outlook_oauth_config
from app.database import MetadataRepository
from app.embeddings import HashEmbeddingProvider
from app.integrations.local_bridge_server import ensure_local_bridge
from app.retrieval import HybridRetriever
from app.runtime import get_runtime_paths


def check_first_run() -> dict:
    settings = Settings.from_environment()
    settings.ensure_directories()
    runtime = get_runtime_paths(settings.data_dir.parent) if settings.database_path.name == "archive.db" else get_runtime_paths()
    repository = MetadataRepository(settings.database_path)
    repository.initialize()
    with repository.connect() as db:
        docs = db.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        accounts = db.execute("SELECT COUNT(*) FROM connector_accounts").fetchone()[0]
    retriever_ok = True
    try:
        HybridRetriever(repository, HashEmbeddingProvider())
    except Exception:
        retriever_ok = False
    bridge = ensure_local_bridge(repository, HashEmbeddingProvider())
    google_ready = bool(google_setting("GOOGLE_OAUTH_CLIENT_ID"))
    dropbox_ready = load_dropbox_oauth_config().is_configured
    outlook_ready = load_outlook_oauth_config().is_configured
    return {
        "runtime_paths": _status(all(path.exists() for path in [settings.data_dir, runtime.cache_dir, runtime.log_dir, runtime.temp_dir])),
        "database": _status(settings.database_path.exists()),
        "migrations": _status(True),
        "search_initialization": _status(retriever_ok),
        "embedding_provider": _status(True),
        "ocr_dependency": _check_tesseract(),
        "keyring": _check_keyring(),
        "local_bridge": _status(bridge.status == "READY"),
        "oauth_provider_configuration": {
            "google": _status(google_ready, warn=True),
            "dropbox": _status(dropbox_ready, warn=True),
            "microsoft": _status(outlook_ready, warn=True),
        },
        "no_user_data": _status(docs == 0 and accounts == 0),
        "database_path": str(settings.database_path),
    }


def _check_tesseract() -> str:
    from shutil import which

    return "PASS" if which("tesseract") else "WARN"


def _check_keyring() -> str:
    try:
        import keyring  # noqa: F401
    except Exception:
        return "WARN"
    return "PASS"


def _status(ok: bool, warn: bool = False) -> str:
    if ok:
        return "PASS"
    return "WARN" if warn else "FAIL"


def main() -> int:
    result = check_first_run()
    print(json.dumps(result, indent=2))
    return 0 if all(value != "FAIL" for value in _flatten(result)) else 1


def _flatten(value):
    if isinstance(value, dict):
        for child in value.values():
            yield from _flatten(child)
    else:
        yield value


if __name__ == "__main__":
    raise SystemExit(main())
