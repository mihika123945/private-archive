from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from app.config import Settings
from app.database import MetadataRepository
from app.runtime import get_runtime_paths
from scripts.build_pilot_package import build_pilot_package
from scripts.check_distribution_clean import check_distribution_clean


def test_runtime_paths_default_to_user_appdata_without_repo_data(monkeypatch, tmp_path):
    appdata = tmp_path / "User With Spaces" / "AppData" / "Local"
    monkeypatch.delenv("LOCAL_RAG_DATA_DIR", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(appdata))
    monkeypatch.delenv("PRIVATE_ARCHIVE_HOME", raising=False)

    settings = Settings.from_environment()
    settings.ensure_directories()

    assert settings.database_path == appdata / "PrivateArchive" / "data" / "archive.db"
    assert settings.database_path.parent.exists()
    assert "VectorDB-tool" not in str(settings.database_path)


def test_local_rag_data_dir_override_preserves_existing_dev_behavior(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCAL_RAG_DATA_DIR", str(tmp_path / "dev-data"))

    settings = Settings.from_environment()
    settings.ensure_directories()

    assert settings.database_path == tmp_path / "dev-data" / "metadata.db"
    assert settings.data_dir.exists()


def test_fresh_install_initializes_empty_runtime(monkeypatch, tmp_path):
    monkeypatch.delenv("LOCAL_RAG_DATA_DIR", raising=False)
    monkeypatch.setenv("PRIVATE_ARCHIVE_HOME", str(tmp_path / "Fresh User" / "PrivateArchive"))

    settings = Settings.from_environment()
    settings.ensure_directories()
    repository = MetadataRepository(settings.database_path)
    repository.initialize()

    with repository.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM connector_accounts").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM roots").fetchone()[0] == 0


def test_runtime_directory_structure_created(tmp_path):
    runtime = get_runtime_paths(tmp_path / "PrivateArchive")
    runtime.ensure()

    for path in [
        runtime.data_dir,
        runtime.index_dir,
        runtime.cache_dir,
        runtime.log_dir,
        runtime.temp_dir,
        runtime.config_dir,
        runtime.guides_dir,
        runtime.runtime_dir,
        runtime.backups_dir,
    ]:
        assert path.exists()


def test_distribution_clean_detects_private_runtime_files(tmp_path):
    package = tmp_path / "package"
    package.mkdir()
    (package / "app.py").write_text("safe", encoding="utf-8")
    assert check_distribution_clean(package)["status"] == "PASS"

    (package / "archive.db").write_text("private", encoding="utf-8")
    result = check_distribution_clean(package)

    assert result["status"] == "FAIL"
    assert "archive.db" in result["violations"]


def test_distribution_clean_detects_secret_configs_and_cache(tmp_path):
    package = tmp_path / "package"
    (package / "config").mkdir(parents=True)
    (package / "cache").mkdir()
    (package / "config" / "dropbox_oauth.local.json").write_text("{}", encoding="utf-8")
    (package / "cache" / "doc.txt").write_text("private", encoding="utf-8")

    result = check_distribution_clean(package)

    assert result["status"] == "FAIL"
    assert "config\\dropbox_oauth.local.json" in result["violations"] or "config/dropbox_oauth.local.json" in result["violations"]
    assert "cache\\doc.txt" in result["violations"] or "cache/doc.txt" in result["violations"]


def test_distribution_clean_detects_personal_developer_strings(tmp_path):
    package = tmp_path / "package"
    package.mkdir()
    (package / "README.md").write_text(("Contact " + "Mi" + "hika" + " for setup."), encoding="utf-8")
    (package / "config").mkdir()
    (package / "config" / "dropbox_oauth.example.json").write_text('{"app_key":"PASTE_DROPBOX_APP_KEY_HERE"}', encoding="utf-8")

    result = check_distribution_clean(package)

    assert result["status"] == "FAIL"
    assert "README.md" in result["violations"]
    assert "config\\dropbox_oauth.example.json" not in result["violations"]
    assert "config/dropbox_oauth.example.json" not in result["violations"]


def test_four_accounts_per_provider_have_isolated_refs_cursors_and_scopes(tmp_path):
    repository = MetadataRepository(tmp_path / "state.db")
    repository.initialize()
    providers = ["gmail", "google_drive", "outlook", "dropbox"]
    for provider in providers:
        for index in range(4):
            account_id = f"{provider}:acct{index}"
            repository.ensure_connector(account_id, provider, f"{provider} {index}", "CONNECTED")
            repository.ensure_connector_account(
                account_id,
                account_id,
                f"user{index}@example.com",
                "CONNECTED",
                f"keyring:PrivateArchive/{provider}/{account_id}",
                {"selection": [f"item-{index}"], "date_range": f"range-{index}"},
            )
            with repository.connect() as db:
                db.execute("UPDATE connector_accounts SET sync_cursor=? WHERE account_id=?", (f"cursor-{index}", account_id))

    with repository.connect() as db:
        rows = db.execute("SELECT connector_id,account_id,credential_ref,sync_cursor,scope_json FROM connector_accounts ORDER BY account_id").fetchall()

    assert len(rows) == 16
    assert len({row["credential_ref"] for row in rows}) == 16
    assert all("default" not in row["account_id"] for row in rows)
    assert all(row["sync_cursor"].startswith("cursor-") for row in rows)
    assert all("item-" in row["scope_json"] for row in rows)


def test_disconnect_one_account_preserves_other_accounts_and_indexed_content(tmp_path):
    repository = MetadataRepository(tmp_path / "state.db")
    repository.initialize()
    for account_id in ("gmail:acct0", "gmail:acct1"):
        repository.ensure_connector(account_id, "gmail", account_id, "CONNECTED")
        repository.ensure_connector_account(account_id, account_id, account_id, "CONNECTED", f"keyring:gmail:{account_id}", {})
    with repository.connect() as db:
        db.execute("INSERT INTO documents(document_id,size_bytes,document_status) VALUES('doc1',10,'DISCOVERED')")
        db.execute("UPDATE connector_accounts SET auth_status='DISCONNECTED',status='DISCONNECTED' WHERE account_id='gmail:acct1'")

    with repository.connect() as db:
        active = db.execute("SELECT auth_status FROM connector_accounts WHERE account_id='gmail:acct0'").fetchone()[0]
        disconnected = db.execute("SELECT auth_status FROM connector_accounts WHERE account_id='gmail:acct1'").fetchone()[0]
        docs = db.execute("SELECT COUNT(*) FROM documents").fetchone()[0]

    assert active == "CONNECTED"
    assert disconnected == "DISCONNECTED"
    assert docs == 1


def test_first_run_health_check_script_on_clean_runtime(tmp_path):
    env = os.environ.copy()
    env["PRIVATE_ARCHIVE_HOME"] = str(tmp_path / "Fresh User" / "PrivateArchive")
    env.pop("LOCAL_RAG_DATA_DIR", None)

    result = subprocess.run(
        [sys.executable, "scripts/first_run_health_check.py"],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )
    payload = json.loads(result.stdout)

    assert payload["database"] == "PASS"
    assert payload["no_user_data"] == "PASS"
    assert payload["local_bridge"] == "PASS"


def test_build_pilot_package_excludes_local_secrets_and_runtime_dirs(tmp_path):
    output = tmp_path / "pilot"

    package = build_pilot_package(output)
    result = check_distribution_clean(package)

    assert result["status"] == "PASS"
    assert not (package / "config" / "dropbox_oauth.local.json").exists()
    assert not (package / "config" / "outlook_oauth.local.json").exists()
    assert not (package / "data").exists()
    assert (package / "setup_windows.ps1").exists()
    assert (package / "run_private_archive.bat").exists()
    assert (package / "PILOT_INSTALL_WINDOWS.txt").exists()
