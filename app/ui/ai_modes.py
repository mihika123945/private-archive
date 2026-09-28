from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


ASK_MODE_LOCAL = "Local"
ASK_MODE_SUBSCRIPTION = "Use my AI subscription"
ASK_MODE_API_KEY = "API key"
GUIDE_DIR = Path(__file__).resolve().parents[2] / "private_archive_guides"


@dataclass(frozen=True)
class ProviderCard:
    provider_id: str
    name: str
    short_name: str
    description: str
    privacy: str
    guide_file: str = ""
    requires_api_key: bool = False


def answer_mode_options() -> list[str]:
    return [ASK_MODE_LOCAL, ASK_MODE_SUBSCRIPTION, ASK_MODE_API_KEY]


def default_answer_mode() -> str:
    return ASK_MODE_LOCAL


def privacy_label(mode: str) -> str:
    if mode == ASK_MODE_SUBSCRIPTION:
        return "Only retrieved evidence for your question is made available to the external AI tool."
    if mode == ASK_MODE_API_KEY:
        return "Your question and selected retrieved evidence are sent to the selected API provider."
    return "Nothing is sent to an external AI service."


def subscription_providers() -> list[ProviderCard]:
    return [
        ProviderCard(
            "openai_codex",
            "OpenAI — Codex",
            "Codex",
            "Use your ChatGPT or Codex subscription with Private Archive.",
            "Only bounded retrieved evidence is shared with the AI tool, not your full archive.",
            "openai_codex_setup.txt",
        ),
        ProviderCard(
            "anthropic_claude_code",
            "Anthropic — Claude Code",
            "Claude Code",
            "Use your Claude or Claude Code subscription with Private Archive.",
            "Only evidence returned by the bridge is shared with Claude.",
            "anthropic_claude_code_setup.txt",
        ),
        ProviderCard(
            "google_gemini_developer_tools",
            "Google — Gemini Developer Tools",
            "Gemini Developer Tools",
            "Use supported Gemini developer-agent tooling with Private Archive.",
            "Only selected evidence blocks leave this app through the tool you choose.",
            "google_gemini_setup.txt",
        ),
    ]


def api_key_providers() -> list[ProviderCard]:
    return [
        ProviderCard("openai", "OpenAI", "OpenAI", "Future in-app AI answers using your OpenAI API key.", privacy_label(ASK_MODE_API_KEY), requires_api_key=True),
        ProviderCard("anthropic", "Anthropic", "Anthropic", "Future in-app AI answers using your Anthropic API key.", privacy_label(ASK_MODE_API_KEY), requires_api_key=True),
        ProviderCard("gemini", "Google Gemini", "Google Gemini", "Future in-app AI answers using your Gemini API key.", privacy_label(ASK_MODE_API_KEY), requires_api_key=True),
    ]


def setup_prompt(provider_name: str) -> str:
    tool_name = {
        "OpenAI — Codex": "Codex",
        "Anthropic — Claude Code": "Claude Code",
        "Google — Gemini Developer Tools": "Gemini Developer Tools",
    }.get(provider_name, provider_name)
    return f"""You have access to my local Private Archive retrieval bridge.

Whenever I ask a question about my personal archive, documents, email, files, or stored information:

1. Query Private Archive first using its local read-only archive bridge.
2. Use only the evidence returned by Private Archive to answer archive-specific factual claims.
3. For follow-up questions, resolve the follow-up into a standalone archive query and query Private Archive again.
4. Do not answer archive-specific questions from memory alone.
5. If Private Archive returns insufficient evidence, tell me that the archive did not contain enough evidence.
6. Cite the returned document, page, sheet, email subject, or other source metadata when available.
7. Do not directly inspect Private Archive's SQLite database, FAISS index, cache, credentials, or raw internal files.

Use the configured Private Archive local bridge/tool when archive evidence is needed. This setup is for {tool_name}; availability depends on the AI plan and supported desktop/developer tools."""


def provider_by_id(provider_id: str) -> ProviderCard:
    for provider in subscription_providers():
        if provider.provider_id == provider_id:
            return provider
    raise ValueError("Unknown AI subscription provider.")


def beginner_guide_path(provider_id: str) -> Path:
    provider = provider_by_id(provider_id)
    return validate_guide_path(GUIDE_DIR / provider.guide_file)


def validate_guide_path(path: Path) -> Path:
    guide_dir = GUIDE_DIR.resolve()
    candidate = Path(path).resolve()
    if candidate.suffix.lower() != ".txt":
        raise ValueError("Only setup guide text files can be opened.")
    if guide_dir not in candidate.parents:
        raise ValueError("Setup guide path must stay inside the app guide directory.")
    if not candidate.exists():
        raise FileNotFoundError(candidate)
    return candidate


def guide_text(provider_id: str) -> str:
    return beginner_guide_path(provider_id).read_text(encoding="utf-8")


def open_beginner_guide(provider_id: str, opener=None) -> Path:
    path = beginner_guide_path(provider_id)
    if opener is None:
        import os

        opener = os.startfile
    opener(str(path))
    return path
