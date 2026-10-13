from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.check_distribution_clean import check_distribution_clean


EXCLUDE_DIRS = {
    ".git", ".venv", "venv", ".pytest_cache", "__pycache__", "data", "data-real-validation",
    "debug", "demo_runtime", "cache", "logs", "temp", ".streamlit", "evaluation", "local_archive_rag.egg-info",
}
EXCLUDE_FILES = {".env", ".streamlit/secrets.toml", "config/dropbox_oauth.local.json", "config/outlook_oauth.local.json"}


def build_pilot_package(output: Path) -> Path:
    target = output.resolve()
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    for item in ROOT.iterdir():
        rel = item.relative_to(ROOT).as_posix()
        if _excluded(rel):
            continue
        dest = target / item.name
        if item.is_dir():
            shutil.copytree(item, dest, ignore=_copy_ignore)
        else:
            shutil.copy2(item, dest)
    result = check_distribution_clean(target)
    if result["status"] != "PASS":
        raise RuntimeError(f"Package is not clean: {result['violations']}")
    return target


def _excluded(rel: str) -> bool:
    name = Path(rel).name
    return (
        rel in EXCLUDE_FILES
        or rel in EXCLUDE_DIRS
        or rel.endswith(".local.json")
        or name.startswith("client_secret")
        or name.startswith("token")
        or name in {"credentials.json", "tokens.json", "secrets.toml"}
    )


def _copy_ignore(directory: str, names: list[str]) -> set[str]:
    ignored = {"__pycache__"}
    base = Path(directory)
    for name in names:
        rel = (base / name).relative_to(ROOT).as_posix() if (base / name).is_relative_to(ROOT) else name
        if _excluded(rel) or name.endswith(".pyc") or name.endswith(".local.json") or name.startswith("client_secret"):
            ignored.add(name)
    return ignored


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=ROOT.parent / "PrivateArchivePilot")
    args = parser.parse_args()
    path = build_pilot_package(args.out)
    print(f"Pilot package created: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
