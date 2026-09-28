from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.chunking import ChunkingService
from app.connectors.credentials import CredentialStore
from app.database import KnowledgeRepository, MetadataRepository
from app.embeddings import EmbeddingService, HashEmbeddingProvider
from app.ingestion import FolderScanner
from app.integrations import ArchiveBridge
from app.integrations.local_bridge_server import BRIDGE_HOST, MAX_REQUEST_BYTES, ensure_local_bridge, request_bridge
from app.integrations.llm import LLMCredentialManager, LLM_KEYRING_SERVICE
from app.parsers.registry import ParserRegistry
from app.parsers.service import ParseWorker
from app.services import ArchiveSearchService
from app.ui.ai_modes import (
    ASK_MODE_API_KEY,
    ASK_MODE_LOCAL,
    ASK_MODE_SUBSCRIPTION,
    answer_mode_options,
    api_key_providers,
    beginner_guide_path,
    default_answer_mode,
    guide_text,
    open_beginner_guide,
    privacy_label,
    setup_prompt,
    subscription_providers,
    validate_guide_path,
)


class MemoryCredentialStore:
    def __init__(self) -> None:
        self.records: dict[tuple[str, str], str] = {}
        self.secret_writes: list[tuple[str, str, type, int]] = []

    def get(self, service: str, account: str) -> dict | None:
        return None

    def set(self, service: str, account: str, value: dict) -> None:
        raise AssertionError("Plain dict credentials should not be used for API keys.")

    def get_secret(self, service: str, account: str) -> str | None:
        return self.records.get((service, account))

    def set_secret(self, service: str, account: str, value: str) -> None:
        self.secret_writes.append((service, account, type(value), len(value)))
        self.records[(service, account)] = value

    def delete(self, service: str, account: str) -> None:
        self.records.pop((service, account), None)


def _indexed_repo(tmp_path: Path) -> tuple[MetadataRepository, Path]:
    root = tmp_path / "archive"
    root.mkdir()
    (root / "insurance.txt").write_text("Annual insurance premium was $1,842 for the policy year.", encoding="utf-8")
    (root / "science.txt").write_text("The CNN achieved 96.7% accuracy on the validation dataset.", encoding="utf-8")
    db_path = tmp_path / "state.db"
    repo = MetadataRepository(db_path)
    KnowledgeRepository(repo).initialize()
    FolderScanner(repo).scan(root)
    ParseWorker(repo, ParserRegistry()).run(1000)
    ChunkingService(repo).run()
    EmbeddingService(repo, HashEmbeddingProvider()).run()
    return repo, db_path


def test_local_mode_is_default_and_privacy_text_is_clear():
    assert default_answer_mode() == ASK_MODE_LOCAL
    assert answer_mode_options() == [ASK_MODE_LOCAL, ASK_MODE_SUBSCRIPTION, ASK_MODE_API_KEY]
    assert "Nothing is sent" in privacy_label(ASK_MODE_LOCAL)
    assert "retrieved evidence" in privacy_label(ASK_MODE_SUBSCRIPTION)
    assert "selected API provider" in privacy_label(ASK_MODE_API_KEY)


def test_subscription_mode_never_requires_api_key():
    providers = subscription_providers()
    assert providers
    assert all(not provider.requires_api_key for provider in providers)
    prompt = setup_prompt(providers[0].name)
    assert "Query Private Archive first" in prompt
    assert "follow-up" in prompt
    assert "Do not answer archive-specific questions from memory alone" in prompt
    assert "Do not directly inspect" in prompt


def test_subscription_provider_names_are_developer_tool_specific():
    names = [provider.name for provider in subscription_providers()]
    assert names == ["OpenAI — Codex", "Anthropic — Claude Code", "Google — Gemini Developer Tools"]
    assert "ChatGPT / Codex" not in names
    assert "Claude / Claude Code" not in names
    assert "Gemini" not in names


def test_beginner_guides_exist_and_use_non_generic_browser_chat_language():
    expected_titles = {
        "openai_codex": "PRIVATE ARCHIVE + OPENAI CODEX",
        "anthropic_claude_code": "PRIVATE ARCHIVE + ANTHROPIC CLAUDE CODE",
        "google_gemini_developer_tools": "PRIVATE ARCHIVE + GOOGLE GEMINI DEVELOPER TOOLS",
    }
    for provider_id, title in expected_titles.items():
        path = beginner_guide_path(provider_id)
        text = guide_text(provider_id)
        assert path.exists()
        assert path.suffix == ".txt"
        assert title in text
        assert "What was my insurance premium last year?" in text
        assert "When was that payment due?" in text
        assert "may need to paste the Private Archive setup instructions again" in text
    assert "Regular Claude browser chat may not be able to access Private Archive" in guide_text("anthropic_claude_code")
    assert "Regular Gemini browser chat may not be able to access Private Archive" in guide_text("google_gemini_developer_tools")


def test_guide_opening_only_allows_known_text_files(tmp_path):
    opened: list[str] = []
    path = open_beginner_guide("openai_codex", opener=opened.append)
    assert opened == [str(path)]

    with pytest.raises(ValueError, match="inside the app guide directory"):
        validate_guide_path(tmp_path / "outside.txt")
    with pytest.raises(ValueError, match="Only setup guide text files"):
        validate_guide_path(beginner_guide_path("openai_codex").with_suffix(".exe"))


def test_api_mode_stores_key_only_through_secret_store():
    store = MemoryCredentialStore()
    manager = LLMCredentialManager(store)

    manager.save_api_key("openai", "sk-test-value")

    assert manager.is_configured("openai")
    assert store.secret_writes == [(LLM_KEYRING_SERVICE, "llm-api-key-openai", str, len("sk-test-value"))]
    manager.remove_api_key("openai")
    assert not manager.is_configured("openai")


def test_api_provider_statuses_are_placeholders_not_fake_calls():
    providers = api_key_providers()
    assert {provider.provider_id for provider in providers} == {"openai", "anthropic", "gemini"}
    assert all(provider.requires_api_key for provider in providers)


def test_archive_bridge_is_read_only_and_bounds_evidence(tmp_path):
    repo, _ = _indexed_repo(tmp_path)
    service = ArchiveSearchService(repo, HashEmbeddingProvider(), max_chars_per_block=45)
    bridge = ArchiveBridge(service)

    payload = bridge.search_archive("insurance premium", limit=5)

    assert payload["evidence"]
    assert len(payload["evidence"][0]["text"]) <= 45
    assert "absolute_path" not in json.dumps(payload)
    assert "chunk_id" not in json.dumps(payload)
    assert not any(hasattr(bridge, name) for name in ("delete", "write", "move", "edit", "reindex"))


def test_bridge_health_reports_index_available(tmp_path):
    repo, _ = _indexed_repo(tmp_path)
    bridge = ArchiveBridge(ArchiveSearchService(repo, HashEmbeddingProvider()))

    status = bridge.health_check()

    assert status.state == "READY"
    assert status.details["database_available"] is True
    assert status.details["index_available"] is True
    assert status.details["cli_available"] is True


def test_archive_query_cli_json_is_valid_and_safe(tmp_path):
    _, db_path = _indexed_repo(tmp_path)
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)

    result = subprocess.run(
        [
            sys.executable,
            "scripts/archive_query.py",
            "search",
            "CNN accuracy",
            "--db",
            str(db_path),
            "--provider",
            "hash",
            "--json",
        ],
        cwd=Path(__file__).resolve().parents[1],
        text=True,
        capture_output=True,
        env=env,
        check=True,
    )

    payload = json.loads(result.stdout)
    assert payload["query"] == "CNN accuracy"
    assert payload["evidence"]
    serialized = json.dumps(payload)
    assert str(tmp_path) not in serialized
    assert "chunk_id" not in serialized
    assert "FutureWarning" not in result.stderr


def test_persistent_bridge_is_localhost_read_only_and_reuses_runtime(tmp_path):
    repo, _ = _indexed_repo(tmp_path)
    runtime = ensure_local_bridge(repo, HashEmbeddingProvider(), preferred_port=8895)

    payload = request_bridge("/search", {"query": "insurance premium", "limit": 5}, runtime.base_url)
    second = ensure_local_bridge(repo, HashEmbeddingProvider(), preferred_port=8895)

    assert runtime.host == BRIDGE_HOST == "127.0.0.1"
    assert runtime.status == "READY"
    assert second.port == runtime.port
    assert payload["evidence"]
    assert "delete" not in payload
    assert runtime.to_dict()["read_only"] is True
    assert runtime.to_dict()["external_network_exposure"] is False


def test_persistent_bridge_rejects_large_requests(tmp_path):
    repo, _ = _indexed_repo(tmp_path)
    runtime = ensure_local_bridge(repo, HashEmbeddingProvider(), preferred_port=8905)

    with pytest.raises(RuntimeError):
        request_bridge("/search", {"query": "x" * (MAX_REQUEST_BYTES + 1), "limit": 5}, runtime.base_url)


def test_cli_prefers_persistent_bridge_when_available(tmp_path):
    repo, _ = _indexed_repo(tmp_path)
    runtime = ensure_local_bridge(repo, HashEmbeddingProvider(), preferred_port=8915)

    result = subprocess.run(
        [
            sys.executable,
            "scripts/archive_query.py",
            "search",
            "insurance premium",
            "--bridge-url",
            runtime.base_url,
            "--json",
        ],
        cwd=Path(__file__).resolve().parents[1],
        text=True,
        capture_output=True,
        check=True,
    )

    payload = json.loads(result.stdout)
    assert payload["diagnostics"]["transport"] == "persistent_bridge"
    assert payload["evidence"]


def test_local_ask_service_still_answers_after_bridge_refactor(tmp_path):
    repo, _ = _indexed_repo(tmp_path)
    service = ArchiveSearchService(repo, HashEmbeddingProvider())

    answer = service.ask_local("What accuracy did the CNN achieve?")

    assert "96.7%" in answer.answer
    assert answer.primary
