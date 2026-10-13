from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path


PROHIBITED_NAMES = {
    ".env",
    "secrets.toml",
    "credentials.json",
    "tokens.json",
    "token.json",
}
PROHIBITED_SUFFIXES = {".db", ".sqlite", ".sqlite3", ".faiss", ".index", ".token", ".log", ".pkl", ".pickle"}
PROHIBITED_PATTERNS = [
    re.compile(r"\.env(\..*)?$", re.IGNORECASE),
    re.compile(r".*\.local\.json$", re.IGNORECASE),
    re.compile(r"client_secret.*\.json$", re.IGNORECASE),
    re.compile(r"token.*\.json$", re.IGNORECASE),
    re.compile(r".*(secret|credential|credentials).*\.json$", re.IGNORECASE),
]
PROHIBITED_DIRS = {
    ".venv", "venv", ".pytest_cache", "__pycache__", "data", "data-real-validation",
    "connector-cache", "cache", "logs", "temp", "debug", "demo_runtime", "evaluation/results",
    "evaluation/false_insufficient_contexts",
}
_DEVELOPER_NAME_PARTS = ("mi" + "hika", "ku" + "bad" + "ia")
PROHIBITED_CONTENT = [
    re.compile(_DEVELOPER_NAME_PARTS[0], re.IGNORECASE),
    re.compile(_DEVELOPER_NAME_PARTS[1], re.IGNORECASE),
    re.compile(r"C:\\Users\\" + _DEVELOPER_NAME_PARTS[0], re.IGNORECASE),
    re.compile("ku" + "bad" + "iamiku", re.IGNORECASE),
    re.compile("mi" + "hika" + "ku" + "bad" + "ia", re.IGNORECASE),
    re.compile("ari" + "zona\\.edu", re.IGNORECASE),
    re.compile("GOC" + r"SPX-[A-Za-z0-9_-]+"),
    re.compile("AI" + r"za[0-9A-Za-z_-]{20,}"),
    re.compile("ya" + r"29\.[0-9A-Za-z._-]+"),
    re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]{20,}", re.IGNORECASE),
]
TEXT_SUFFIXES = {".py", ".md", ".txt", ".json", ".toml", ".ps1", ".bat", ".yml", ".yaml", ".cfg", ".ini", ".html", ".js", ".css"}


def check_distribution_clean(path: Path) -> dict:
    root = path.resolve()
    violations = []
    for item in root.rglob("*"):
        rel = item.relative_to(root)
        rel_text = rel.as_posix()
        parts = set(rel.parts)
        if parts & PROHIBITED_DIRS or any(rel_text.startswith(directory + "/") for directory in PROHIBITED_DIRS if "/" in directory):
            violations.append(str(rel))
            continue
        if item.is_file():
            if _is_private_file(item):
                violations.append(str(rel))
            elif _has_prohibited_content(item):
                violations.append(str(rel))
    return {"path": str(root), "violations": sorted(set(violations)), "status": "PASS" if not violations else "FAIL"}


def _is_private_file(path: Path) -> bool:
    name = path.name
    if name in PROHIBITED_NAMES:
        return True
    if path.suffix.lower() in PROHIBITED_SUFFIXES:
        return True
    return any(pattern.match(name) for pattern in PROHIBITED_PATTERNS)


def _has_prohibited_content(path: Path) -> bool:
    if path.suffix.lower() not in TEXT_SUFFIXES:
        return False
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    return any(pattern.search(text) for pattern in PROHIBITED_CONTENT)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("path", nargs="?", default=".")
    args = parser.parse_args()
    result = check_distribution_clean(Path(args.path))
    print(json.dumps(result, indent=2))
    return 0 if result["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
