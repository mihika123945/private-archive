from __future__ import annotations

import os
import json
import platform
from pathlib import Path

import streamlit as st
import streamlit.components.v1 as components

from app.config import Settings
from app.answering import LocalArchiveAnswerService, grounded_turn_from_answer
from app.connectors.content import ContentAccessor, reconcile_managed_cache, release_confirmed_releasable
from app.connectors.dropbox_config import load_dropbox_oauth_config
from app.connectors.google_config import google_setting
from app.connectors.outlook_config import load_outlook_oauth_config
from app.database import MetadataRepository
from app.demo import EXAMPLE_QUERIES, demo_status_cards, ensure_demo_seed, is_demo_mode, reset_demo_runtime
from app.embeddings import HashEmbeddingProvider, SentenceTransformerProvider
from app.ingestion import FolderScanner
from app.ingestion.file_availability import discover_icloud_drive_paths, provider_name_for_path
from app.integrations import ArchiveBridge, ensure_local_bridge
from app.integrations.local_bridge_server import request_bridge
from app.integrations.llm import LLMCredentialManager
from app.ingestion.reindex import ChunkReindexService
from app.parsers.registry import ParserRegistry
from app.retrieval import HybridRetriever
from app.services import ArchiveSearchService
from app.ui.ai_modes import (
    ASK_MODE_API_KEY,
    ASK_MODE_LOCAL,
    ASK_MODE_SUBSCRIPTION,
    answer_mode_options,
    api_key_providers,
    guide_text,
    open_beginner_guide,
    default_answer_mode,
    privacy_label,
    setup_prompt,
    subscription_providers,
)
from app.ui.dropbox_ui import render_dropbox_panel
from app.ui.gmail_ui import render_gmail_panel
from app.ui.google_drive_ui import render_google_drive_panel
from app.ui.outlook_ui import render_outlook_panel
from app.ui.processing_queue import process_queue_items, processing_connectors, render_processing_queue
from app.ui.view_models import friendly_source, friendly_state, friendly_target, friendly_type, normalize_section_metadata, public_source_path


st.set_page_config(page_title="Private Archive", page_icon="lock", layout="wide")
CONNECTOR_ID_PREFIXES = ("outlook:", "gmail:", "google_drive:", "dropbox:")

settings = Settings.from_environment()
settings.ensure_directories()
repository = MetadataRepository(settings.database_path)
repository.initialize()
ensure_demo_seed(repository)


@st.cache_resource
def load_embedding(choice: str):
    return SentenceTransformerProvider() if choice.startswith("all-MiniLM") else HashEmbeddingProvider()


def embedding_provider():
    if is_demo_mode():
        st.sidebar.caption("Portfolio demo uses deterministic offline search only.")
        return HashEmbeddingProvider()
    choice = st.sidebar.selectbox("Search model", ["all-MiniLM-L6-v2 (recommended)", "Offline hash fallback"])
    try:
        return load_embedding(choice)
    except Exception as error:
        st.sidebar.warning(f"Local search model unavailable; using offline fallback. {error}")
        return HashEmbeddingProvider()


def counts() -> dict:
    with repository.connect() as db:
        local = db.execute("SELECT COUNT(*) FROM roots WHERE absolute_path NOT LIKE 'connector://%' AND storage_hint<>'REMOVED_FROM_APP'").fetchone()[0]
        connectors = db.execute("SELECT connector_type,status FROM connectors").fetchall()
        discovered = db.execute("SELECT COUNT(*) FROM document_sources").fetchone()[0]
        searchable = db.execute("SELECT COUNT(*) FROM document_sources WHERE progressive_state='FULLY_INDEXED'").fetchone()[0]
        review = db.execute("SELECT COUNT(*) FROM document_sources WHERE progressive_state IN ('LOW_CONFIDENCE','NEEDS_REVIEW')").fetchone()[0]
        latest_scan = repository.latest_scan()
    return {
        "local_roots": local,
        "connectors": [dict(row) for row in connectors],
        "discovered": discovered,
        "searchable": searchable,
        "review": review,
        "latest_scan": latest_scan,
    }


def go(page: str) -> None:
    st.session_state["page_next"] = page
    st.rerun()


def render_demo_banner() -> None:
    if not is_demo_mode():
        return
    st.info("Public Portfolio Demo Mode: using synthetic local demo data only. Live OAuth, keyring access, real cloud sync, and external AI are disabled.")


def render_demo_sources() -> None:
    st.caption("This page shows synthetic source cards so recruiters can inspect the multi-source UX without connecting real accounts.")
    cards = demo_status_cards()
    cols = st.columns(3)
    for index, card in enumerate(cards):
        with cols[index % 3]:
            st.subheader(card["Source"])
            st.write(card["Status"])
            st.caption(card["Access"])
    st.divider()
    st.subheader("Demo source inventory")
    with repository.connect() as db:
        rows = db.execute("""SELECT filename,source_location,connector_type,progressive_state,processing_level
            FROM document_sources
            WHERE document_id LIKE 'demo_%'
            ORDER BY source_location,filename""").fetchall()
    st.dataframe(
        [
            {
                "File": row["filename"],
                "Source": row["source_location"] or friendly_source(row["connector_type"] or "local"),
                "State": friendly_state(row["progressive_state"], row["processing_level"]),
            }
            for row in rows
        ],
        use_container_width=True,
        hide_index=True,
    )
    st.caption("Cloud connection controls are intentionally disabled in demo mode.")
    if st.button("Reset synthetic demo data"):
        reset_demo_runtime()
        st.success("Demo runtime reset. Reloading synthetic data...")
        st.rerun()


def _render_example_query_buttons(target_key: str, label: str) -> None:
    st.write(label)
    cols = st.columns(2)
    for index, item in enumerate(EXAMPLE_QUERIES):
        if cols[index % 2].button(item.question, key=f"{target_key}_example_{index}"):
            st.session_state[target_key] = item.question
            st.rerun()


def render_home() -> None:
    c = counts()
    st.title("Private Archive")
    render_demo_banner()
    st.caption("Local search and answers across files you choose.")
    cols = st.columns(4)
    cols[0].metric("Files found", f"{c['discovered']:,}")
    cols[1].metric("Searchable", f"{c['searchable']:,}")
    cols[2].metric("Needs review", f"{c['review']:,}")
    cols[3].metric("Connected sources", f"{len(c['connectors']):,}")

    actions = st.columns(4)
    if actions[0].button("Add or manage sources", use_container_width=True):
        go("Sources")
    if actions[1].button("Process files", use_container_width=True):
        go("Processing")
    if actions[2].button("Search archive", use_container_width=True):
        go("Search")
    if actions[3].button("Ask Archive", use_container_width=True):
        go("Ask Archive")

    st.subheader("Sources")
    local_roots = c["local_roots"]
    connectors = {row["connector_type"]: row["status"] for row in c["connectors"]}
    source_cols = st.columns(5)
    source_cols[0].write("Local files")
    source_cols[0].caption(f"{local_roots} folder(s) scanned" if local_roots else "No folders scanned yet")
    source_cols[1].write("Google Drive")
    source_cols[1].caption(connectors.get("google_drive", "Not connected").title())
    source_cols[2].write("Gmail")
    source_cols[2].caption(connectors.get("gmail", "Not connected").title())
    source_cols[3].write("Dropbox")
    source_cols[3].caption(connectors.get("dropbox", "Not connected").title())
    source_cols[4].write("Outlook")
    source_cols[4].caption(connectors.get("outlook", "Not connected").title())

    latest = c["latest_scan"]
    if latest:
        st.subheader("Latest local scan")
        scan_cols = st.columns(4)
        scan_cols[0].metric("Files", f"{latest['files_seen']:,}")
        scan_cols[1].metric("Supported", latest["supported_files"])
        scan_cols[2].metric("Deferred", latest["deferred_files"])
        scan_cols[3].metric("Status", latest["status"].title())
        with st.expander("Advanced scan details"):
            st.json({key: latest[key] for key in ("root_path", "storage_hint", "traversal_seconds", "metadata_seconds", "database_seconds", "hashing_seconds", "total_seconds")})
    local_inventory = _local_inventory_rows()
    if local_inventory:
        st.subheader("Recent local files")
        st.dataframe(local_inventory[:50], use_container_width=True, hide_index=True)


def render_sources() -> None:
    st.title("Sources")
    render_demo_banner()
    if is_demo_mode():
        render_demo_sources()
        return
    st.caption("Choose exactly which local and cloud content this archive can see.")
    _render_oauth_setup_health()
    _render_source_cards()
    tabs = st.tabs(["Local", "Google Drive", "Gmail", "Dropbox", "Outlook", "Storage"])
    with tabs[0]:
        render_local_sources()
    with tabs[1]:
        render_google_drive_panel(repository)
    with tabs[2]:
        render_gmail_panel(repository)
    with tabs[3]:
        render_dropbox_panel(repository)
    with tabs[4]:
        render_outlook_panel(repository)
    with tabs[5]:
        render_storage_settings()


def _render_oauth_setup_health() -> None:
    if is_demo_mode():
        st.info("Demo mode is running with synthetic data. Google, Outlook, Dropbox, Gmail OAuth, keyring access, and live cloud sync are disabled.")
        return
    with st.expander("Setup health"):
        google_ready = bool(google_setting("GOOGLE_OAUTH_CLIENT_ID"))
        dropbox_ready = load_dropbox_oauth_config().is_configured
        outlook_ready = load_outlook_oauth_config().is_configured
        rows = [
            {"Provider": "Google", "Status": "Ready" if google_ready else "Configuration missing"},
            {"Provider": "Microsoft", "Status": "Ready" if outlook_ready else "Configuration missing"},
            {"Provider": "Dropbox", "Status": "Ready" if dropbox_ready else "Configuration missing"},
        ]
        st.dataframe(rows, use_container_width=True, hide_index=True)
        st.caption("Application OAuth configuration is separate from user account tokens. Tokens are created on this computer and stored in the OS credential store.")


def _render_source_cards() -> None:
    c = counts()
    account_counts = _connector_account_counts()
    cols = st.columns(5)
    cols[0].subheader("Local Files")
    cols[0].write(f"{c['local_roots']} location(s)")
    cols[0].caption("Manage or add folders below")
    cols[1].subheader("Google Drive")
    cols[1].write(f"{account_counts.get('google_drive', 0)} account(s)")
    cols[1].caption("Manage files or connect accounts below")
    cols[2].subheader("Gmail")
    cols[2].write(f"{account_counts.get('gmail', 0)} account(s)")
    cols[2].caption("Manage access or connect accounts below")
    cols[3].subheader("Dropbox")
    cols[3].write(f"{account_counts.get('dropbox', 0)} account(s)")
    cols[3].caption("Manage selections or connect accounts below")
    cols[4].subheader("Outlook")
    cols[4].write(f"{account_counts.get('outlook', 0)} account(s)")
    cols[4].caption("Preview metadata or connect accounts below")


def _connector_account_counts() -> dict[str, int]:
    with repository.connect() as db:
        rows = db.execute("""SELECT c.connector_type,COUNT(*) AS count
            FROM connector_accounts ca JOIN connectors c USING(connector_id)
            WHERE ca.auth_status='CONNECTED'
            GROUP BY c.connector_type""").fetchall()
    return {row["connector_type"]: row["count"] for row in rows}


def render_local_sources() -> None:
    st.subheader("Local files")
    with repository.connect() as db:
        roots = db.execute("SELECT absolute_path,storage_hint,created_at FROM roots WHERE absolute_path NOT LIKE 'connector://%' AND storage_hint<>'REMOVED_FROM_APP' ORDER BY created_at DESC").fetchall()
    if roots:
        st.write("Scanned folders")
        for row in roots:
            cols = st.columns([4, 1.2, 1, 1.2])
            cols[0].write(row["absolute_path"])
            provider = provider_name_for_path(Path(row["absolute_path"]))
            cols[1].write("iCloud Drive" if provider == "icloud" else row["storage_hint"])
            cols[2].write("Active")
            if cols[3].button("Remove from app", key=f"local_remove_{row['absolute_path']}"):
                remove_local_root_from_app(repository, row["absolute_path"])
                _refresh_local_inventory_state()
                st.warning("Folder removed from active app scope. Original files were not deleted.")
                st.rerun()
            if provider == "icloud":
                st.caption("iCloud Drive | Status: Connected through this computer. iCloud files are accessed through your computer's iCloud Drive folder.")
    else:
        st.caption("No local folders have been added yet.")

    detected_icloud = discover_icloud_drive_paths()
    if detected_icloud:
        st.write("Detected iCloud Drive folders")
        for index, candidate in enumerate(detected_icloud):
            cols = st.columns([4, 1])
            cols[0].write(str(candidate))
            if cols[1].button("Use", key=f"icloud_use_{index}"):
                st.session_state["local_source_folder_path"] = str(candidate)
                st.rerun()

    if "local_folder_input" in st.session_state and "local_source_folder_path" not in st.session_state:
        try:
            st.session_state["local_source_folder_path"] = normalize_local_folder_input(st.session_state["local_folder_input"])
        except ValueError:
            st.session_state.pop("local_folder_input", None)
    folder = st.text_input("Add another folder", placeholder=r"C:\Users\<you>\Documents", key="local_source_folder_path")
    folder_error = ""
    normalized_folder = ""
    if folder.strip():
        try:
            normalized_folder = normalize_local_folder_input(folder)
        except ValueError:
            folder_error = "Invalid local folder selection. Please select a folder again."
            st.error(folder_error)
    if normalized_folder:
        selected_provider = provider_name_for_path(Path(normalized_folder))
        if selected_provider == "icloud":
            st.info("iCloud files are accessed through your computer's iCloud Drive folder. No Apple sign-in is needed in this app.")
    system = platform.system().lower()
    if system == "windows":
        st.caption("For iCloud Drive on Windows, install iCloud for Windows and enable iCloud Drive, then add that folder here.")
    elif system == "darwin":
        st.caption("For iCloud Drive on macOS, enable iCloud Drive in macOS settings, then choose the iCloud Drive folder.")
    storage = st.selectbox("Storage type", ["unknown", "local SSD/NVMe", "external SSD", "HDD", "network path"])
    if st.button("Scan folder", type="primary", disabled=not normalized_folder or bool(folder_error), key="local_scan_folder_button"):
        try:
            with st.spinner("Reading file details..."):
                result = scan_local_folder(repository, Path(normalized_folder), storage)
            st.success(f"Scan complete: {result.files_seen:,} files found, {result.supported_files:,} ready for processing.")
        except (OSError, ValueError) as error:
            st.error(str(error))
    inventory = _local_inventory_rows()
    if inventory:
        st.write("Local inventory")
        st.dataframe(inventory[:100], use_container_width=True, hide_index=True)


def scan_local_folder(repository: MetadataRepository, folder: Path, storage: str = "unknown"):
    folder = Path(normalize_local_folder_input(str(folder)))
    result = FolderScanner(repository).scan(folder, storage)
    _refresh_local_inventory_state()
    return result


def normalize_local_folder_input(value: str) -> str:
    normalized = str(value or "").strip().strip('"').strip("'").strip()
    if not normalized:
        raise ValueError("Invalid local folder selection. Please select a folder again.")
    if normalized.lower().startswith(CONNECTOR_ID_PREFIXES):
        raise ValueError("Invalid local folder selection. Please select a folder again.")
    if "\x00" in normalized:
        raise ValueError("Invalid local folder selection. Please select a folder again.")
    return normalized


def _refresh_local_inventory_state() -> None:
    for key in ("last_processing_queue_run",):
        st.session_state.pop(key, None)


def _local_inventory_rows(limit: int = 100) -> list[dict]:
    with repository.connect() as db:
        rows = db.execute("""SELECT ds.filename,ds.absolute_path,r.absolute_path AS root_path,ds.availability_status,ds.support_status,ds.progressive_state,ds.scope_status,ds.source_location
            FROM document_sources ds JOIN roots r USING(root_id)
            WHERE ds.connector_type='local'
              AND r.storage_hint<>'REMOVED_FROM_APP'
              AND ds.scope_status='ACTIVE_SCOPE'
            ORDER BY ds.last_seen DESC,ds.filename
            LIMIT ?""", (limit,)).fetchall()
    return [
        {
            "Filename": row["filename"],
            "Root": row["root_path"],
            "Path": public_source_path(row["absolute_path"]),
            "Availability": row["availability_status"],
            "Support": row["support_status"],
            "State": row["progressive_state"],
            "Source": row["source_location"] or "Local",
        }
        for row in rows
    ]


def remove_local_root_from_app(repository: MetadataRepository, root_path: str) -> None:
    prefix = str(Path(root_path))
    with repository.connect() as db:
        db.execute("UPDATE roots SET storage_hint='REMOVED_FROM_APP' WHERE absolute_path=?", (root_path,))
        db.execute("""UPDATE document_sources
            SET scope_status='OUT_OF_SCOPE',availability_status='UNAVAILABLE'
            WHERE connector_type='local' AND (absolute_path=? OR absolute_path LIKE ? OR absolute_path LIKE ?)""", (root_path, prefix.rstrip("\\/") + "\\%", prefix.rstrip("\\/") + "/%"))


def render_storage_settings() -> None:
    st.subheader("Cloud file storage")
    st.radio("Default", ["Process files without keeping local copies", "Keep offline copies", "Metadata only"], index=0, disabled=True)
    cache = ContentAccessor(settings.data_dir / "connector-cache")
    telemetry = cache.telemetry()
    st.write(f"Current temporary cache: {_format_bytes(telemetry.temporary_bytes)}")
    st.write(f"Free disk: {_format_bytes(telemetry.free_bytes)}")
    st.write(f"Reserved free space: {_format_bytes(telemetry.min_free_bytes)}")
    st.write(f"Cache limit: {_format_bytes(telemetry.max_bytes)}")
    st.caption("Storage limits can be changed with CACHE_MAX_BYTES, CACHE_MIN_FREE_BYTES, PROCESSING_BATCH_MAX_ITEMS, PROCESSING_BATCH_MAX_BYTES, and MAX_SINGLE_FILE_BYTES.")
    if st.button(f"Clean temporary cache ({_format_bytes(telemetry.releasable_bytes)})", disabled=telemetry.releasable_bytes <= 0):
        released = release_confirmed_releasable(repository, cache)
        reconciled = reconcile_managed_cache(repository, cache)
        st.success(f"Released {_format_bytes(released + reconciled.released_bytes)} from safely indexed temporary cache.")


def render_processing() -> None:
    st.title("Processing")
    render_demo_banner()
    if is_demo_mode():
        st.info("Demo content is already indexed. Processing Queue is disabled so the public demo cannot touch real files or cloud accounts.")
        return
    st.caption("Turn selected files into searchable local content.")
    provider = embedding_provider()
    render_processing_queue(repository, provider)


def render_search() -> None:
    st.title("Search")
    render_demo_banner()
    provider = embedding_provider()
    retriever = HybridRetriever(repository, provider)
    source_filter = st.radio("Source", _search_source_filters(), horizontal=True, key="search_source_filter")
    account_filter = "All accounts"
    account_options = _search_account_filters(source_filter)
    if len(account_options) > 1:
        account_filter = st.selectbox("Account", account_options, key="search_account_filter")
    if is_demo_mode():
        _render_example_query_buttons("search_query", "Try a demo search")
    query = st.text_input("Search your archive", key="search_query")
    if query:
        results = _filter_results_by_account(_filter_results_by_source(retriever.search(query, 20), source_filter), account_filter)[:10]
        if not results:
            st.info("No matching indexed content found.")
        for result in results:
            source = repository.preferred_source(result.document_id)
            source_label = _display_source_label(source)
            other_sources = _other_source_summary(result.document_id, source)
            section_metadata = _section_metadata(result)
            location = _display_result_location(result, section_metadata)
            category = _display_result_category(source)
            st.markdown(f"**{_display_result_title(result, source, section_metadata)}**")
            st.caption(" | ".join(x for x in (source_label, other_sources, category, location, f"score {result.score:.4f}") if x))
            st.write(result.text[:700])
            with st.expander("Advanced details"):
                st.write(f"Chunk: {result.chunk_id}")
                st.write(f"Document: {result.document_id}")
                st.write(f"Indexed path: {result.relative_path}")
                if section_metadata.get("parent_email_subject"):
                    st.write(f"Parent email subject: {section_metadata['parent_email_subject']}")
                if source:
                    st.write(f"Original location: {public_source_path(source['absolute_path'])}")
                    if not is_demo_mode() and st.button("Open containing folder", key=f"search-open-{result.chunk_id}"):
                        os.startfile(str(Path(source["absolute_path"]).parent))

def render_ask_archive() -> None:
    st.title("Ask your archive")
    render_demo_banner()
    if is_demo_mode():
        st.caption("Portfolio demo mode uses only the local deterministic answer engine and synthetic indexed evidence.")
        st.info("External AI, API keys, subscriptions, live OAuth, and keyring access are disabled in demo mode.")
        _render_example_query_buttons("ask_archive_question", "Try a demo question")
        render_local_ask_mode()
        return
    mode = st.radio(
        "Choose how you want answers",
        answer_mode_options(),
        index=answer_mode_options().index(st.session_state.get("ask_archive_answer_mode", default_answer_mode())),
        horizontal=True,
        key="ask_archive_answer_mode",
    )
    with st.expander("Which should I choose?"):
        st.table(
            [
                {"Mode": "Local answer engine", "External AI": "No", "API key": "No", "Best for": "Fast factual answers"},
                {"Mode": "Use my AI subscription", "External AI": "Your chosen tool", "API key": "No app key", "Best for": "Richer answers with setup"},
                {"Mode": "API key", "External AI": "Selected provider", "API key": "Yes", "Best for": "Future in-app AI answers"},
            ]
        )
    if mode == ASK_MODE_SUBSCRIPTION:
        render_subscription_ask_mode()
        return
    if mode == ASK_MODE_API_KEY:
        render_api_key_ask_mode()
        return
    render_local_ask_mode()


def render_local_ask_mode() -> None:
    st.caption("Local answer engine. Runs entirely on this computer. No external AI or API key required.")
    st.caption("Private | No API cost | Local")
    st.info(privacy_label(ASK_MODE_LOCAL))
    provider = embedding_provider()
    retriever = HybridRetriever(repository, provider)
    service = LocalArchiveAnswerService(repository, retriever)
    if st.button("New conversation"):
        st.session_state["ask_archive_messages"] = []
        st.session_state["ask_archive_grounded_turns"] = []
        st.rerun()
    messages = st.session_state.setdefault("ask_archive_messages", [])
    grounded_turns = st.session_state.setdefault("ask_archive_grounded_turns", [])
    if not messages:
        st.caption("Ask a factual question. Follow-ups still search your indexed archive again.")
    for item in messages:
        with st.chat_message("user"):
            st.write(item["question"])
        with st.chat_message("assistant"):
            answer = item["answer"]
            status_renderer = st.success if answer.status == "ANSWER_FOUND" else st.warning if answer.status == "POSSIBLE_MATCH" else st.info
            status_renderer(answer.status.replace("_", " ").title())
            st.write(answer.answer)
            if answer.primary:
                st.write("Supporting evidence")
                _render_answer_source(answer.primary)
                st.write(answer.primary.display_text or " ".join(answer.primary.result.text.split())[:520])
                with st.expander("View evidence"):
                    st.write(answer.primary.result.text)
                    st.caption(_display_result_location(answer.primary.result, _section_metadata(answer.primary.result)))
            if answer.supporting:
                for index, block in enumerate(answer.supporting, start=1):
                    location = _display_result_location(block.result, _section_metadata(block.result))
                    title = f"{index + 1}. {location or block.result.filename}"
                    snippet = block.display_text or " ".join(block.result.text.split())[:260]
                    st.caption(f"{title}: {snippet}")
                    with st.expander(block.result.filename):
                        _render_answer_source(block)
                        st.write(block.result.text[:1200])
            with st.expander("Advanced details"):
                st.write(f"Resolved retrieval query: {answer.resolved_query or answer.question}")
                st.write(f"Follow-up: {'YES' if answer.is_follow_up else 'NO'}")
                st.write(f"Retrieval performed: {'YES' if answer.retrieval_performed else 'NO'}")
                st.write(f"Latency: {answer.latency_seconds:.3f}s")
                if answer.primary:
                    st.write(f"Chunk: {answer.primary.result.chunk_id}")
                    st.write(f"Document: {answer.primary.result.document_id}")
    question = st.text_input("Ask a follow-up or a new question...", key="ask_archive_question")
    if st.button("Ask", type="primary", disabled=not question.strip()):
        with st.spinner("Searching indexed evidence locally..."):
            answer = service.answer(question, grounded_turns)
        messages.append({"question": question, "answer": answer})
        grounded = grounded_turn_from_answer(answer, len(grounded_turns) + 1)
        if grounded:
            grounded_turns.append(grounded)
            st.session_state["ask_archive_grounded_turns"] = grounded_turns[-5:]
        st.session_state["ask_archive_messages"] = messages[-20:]
        st.rerun()


def render_subscription_ask_mode() -> None:
    st.subheader("Use my AI subscription")
    st.write("Use an AI developer tool you already subscribe to. Private Archive searches locally and shares only the relevant evidence with that AI.")
    st.info("Your archive stays on this computer. When you use an external AI tool, Private Archive provides only the small amount of evidence retrieved for your question.")
    st.caption("These integrations use developer/agent tools that can access Private Archive locally. Regular browser chat may not support this workflow.")

    provider = embedding_provider()
    runtime = ensure_local_bridge(repository, provider)
    ready = runtime.status == "READY"

    st.write("Choose your AI tool")
    providers = subscription_providers()
    selected_id = st.radio(
        "AI tool",
        [provider.provider_id for provider in providers],
        format_func=lambda value: next(provider.name for provider in providers if provider.provider_id == value),
        horizontal=True,
        label_visibility="collapsed",
        key="subscription_provider_v2",
    )
    selected = next(provider for provider in providers if provider.provider_id == selected_id)
    st.markdown(f"**{selected.name}**")
    st.write(selected.description)
    st.caption("Status: Ready for setup" if ready else "Status: Not set up")

    st.subheader("First time using this?")
    st.caption(f"Use this if you haven't installed or used {selected.short_name} before.")
    guide = guide_text(selected.provider_id)
    if st.button("Beginner setup guide", key=f"beginner-guide-{selected.provider_id}"):
        try:
            open_beginner_guide(selected.provider_id)
            st.success("The setup guide opened in your text editor.")
        except Exception:
            st.warning("We couldn't open the guide automatically.")
    st.download_button(
        "Download setup guide",
        guide,
        file_name=selected.guide_file,
        mime="text/plain",
        key=f"download-guide-{selected.provider_id}",
    )

    st.subheader("Already have the AI tool installed?")
    st.caption(f"Copy these setup instructions into {selected.short_name}. If you start a new conversation, you may need to paste them again.")
    prompt = setup_prompt(selected.name)
    _copy_prompt_button(prompt, f"copy-js-{selected.provider_id}")
    if st.button("I finished setup", key=f"setup-done-{selected.provider_id}"):
        st.session_state[f"subscription_setup_done_{selected.provider_id}"] = True
    if st.session_state.get(f"subscription_setup_done_{selected.provider_id}"):
        st.success(f"Ready to use with {selected.name}.")
        st.caption(f"Open {selected.short_name} and ask questions about your archive normally.")
        st.caption('Try asking: "What accuracy did the CNN achieve?" Then ask: "What about SVM?"')
    with st.expander("View setup instructions"):
        st.text_area("Setup instructions", prompt, height=220, key=f"setup-text-{selected.provider_id}")

    with st.expander("How it works"):
        st.write(f"You ask {selected.short_name}")
        st.write(f"{selected.short_name} asks Private Archive")
        st.write("Private Archive searches your archive locally")
        st.write("Relevant evidence is returned")
        st.write(f"{selected.short_name} answers")
        st.caption(f"Your full archive is not uploaded to {selected.short_name}.")

    with st.expander("Advanced"):
        st.write("Connection")
        st.write(f"Private Archive connection: {'Ready' if ready else 'Not set up'}")
        st.write(f"Localhost only: {'Yes' if runtime.host == '127.0.0.1' else 'No'}")
        st.write(f"Port: {runtime.port}")
        st.write("Read-only: Yes")
        st.write("External network exposure: No")
        st.write("Bridge health")
        st.json(runtime.to_dict())
        st.write("Command-line access")
        st.code('python scripts/archive_query.py ask "What accuracy did the CNN achieve?" --json', language="powershell")
        st.caption("Advanced users can call the CLI directly. It uses the warm local bridge when available.")
        st.divider()
        st.write("Test archive retrieval")
        st.caption("Use this to verify what evidence Private Archive would return to an AI tool.")
        question = st.text_input("Question", key="subscription_retrieval_test_question")
        if st.button("Run retrieval test", disabled=not question.strip(), key="subscription-retrieval-test"):
            try:
                st.json(request_bridge("/search", {"query": question, "limit": 5}, runtime.base_url))
            except Exception:
                bridge = ArchiveBridge(ArchiveSearchService(repository, provider))
                st.json(bridge.get_evidence(question, limit=5))
        st.write("Diagnostics")
        st.caption("No write, reindex, credential, source download, or arbitrary file access endpoints are exposed.")


def _copy_prompt_button(prompt: str, key: str) -> None:
    escaped = json.dumps(prompt)
    components.html(
        f"""
        <button id="{key}" style="padding:0.5rem 0.85rem;border:1px solid #ff4b4b;border-radius:6px;background:#ff4b4b;color:white;cursor:pointer;font-weight:600;">Copy setup instructions</button>
        <span id="{key}-status" style="margin-left:0.5rem;font-family:sans-serif;font-size:0.85rem;"></span>
        <script>
        const button = document.getElementById({json.dumps(key)});
        const status = document.getElementById({json.dumps(key + "-status")});
        button.onclick = async () => {{
            try {{
                await navigator.clipboard.writeText({escaped});
                status.textContent = "Copied. Paste this into your AI tool, then ask your questions there.";
            }} catch (error) {{
                status.textContent = "Select the setup text below and copy it.";
            }}
        }};
        </script>
        """,
        height=42,
    )


def render_api_key_ask_mode() -> None:
    st.caption("Use your own LLM API key for future AI-generated answers inside Private Archive. API charges are billed by your provider.")
    st.info(privacy_label(ASK_MODE_API_KEY))
    providers = api_key_providers()
    selected_name = st.selectbox("API provider", [provider.name for provider in providers], key="api_key_provider")
    selected = next(provider for provider in providers if provider.name == selected_name)
    try:
        manager = LLMCredentialManager()
        status = manager.safe_status(selected.provider_id)
        st.write("Configured" if status.configured else "Not configured")
    except Exception as error:
        st.warning(f"Secure credential store unavailable: {type(error).__name__}: {error}")
        return
    st.write("Coming next: in-app API answering. Real API calls are not enabled yet.")
    with st.form(f"api-key-form-{selected.provider_id}", clear_on_submit=True):
        api_key = st.text_input("API key", type="password", key=f"api-key-input-{selected.provider_id}")
        saved = st.form_submit_button("Save key")
        if saved:
            try:
                manager.save_api_key(selected.provider_id, api_key)
                st.success("API key saved securely.")
            except Exception as error:
                st.error(f"Could not save API key securely: {type(error).__name__}: {error}")
    if st.button("Remove key", key=f"remove-api-key-{selected.provider_id}"):
        try:
            manager.remove_api_key(selected.provider_id)
            st.success("API key removed.")
        except Exception as error:
            st.error(f"Could not remove API key: {type(error).__name__}: {error}")


def _render_answer_source(block) -> None:
    st.markdown("**Source**")
    st.write(block.result.filename)
    details = [block.source_label]
    if block.section:
        details.append(f"Section: {block.section}")
    if block.result.page_number:
        details.append(f"Page: {block.result.page_number}")
    if block.result.sheet_name:
        row_range = f", rows {block.result.row_start}-{block.result.row_end}" if block.result.row_start and block.result.row_end else ""
        details.append(f"Sheet: {block.result.sheet_name}{row_range}")
    for label, value in (("Subject", block.subject), ("Sender", block.sender), ("Date", block.date), ("Attachment", block.attachment)):
        if value:
            details.append(f"{label}: {value}")
    st.caption(" | ".join(details))


def _filter_results_by_source(results, source_filter: str):
    if source_filter == "All":
        return results
    filtered = []
    for result in results:
        source = repository.preferred_source(result.document_id)
        connector_type = source["connector_type"] if source and "connector_type" in source.keys() else "local"
        if friendly_source(connector_type) == source_filter:
            filtered.append(result)
    return filtered


def _search_source_filters() -> list[str]:
    labels = ["All", "Local"]
    with repository.connect() as db:
        types = [row[0] for row in db.execute("SELECT DISTINCT connector_type FROM document_sources UNION SELECT DISTINCT connector_type FROM source_items").fetchall()]
    for connector_type in sorted(t for t in types if t and t != "local"):
        label = friendly_source(connector_type)
        if label not in labels:
            labels.append(label)
    for label in ("Google Drive", "Gmail", "Dropbox", "Outlook"):
        if label not in labels:
            labels.append(label)
    return labels


def _search_account_filters(source_filter: str) -> list[str]:
    if source_filter in {"All", "Local"}:
        return ["All accounts"]
    connector_type = source_filter.lower().replace(" ", "_")
    with repository.connect() as db:
        rows = db.execute("""SELECT DISTINCT COALESCE(ca.email_address,ca.display_name,ca.account_identifier,ca.account_id) AS label
            FROM document_sources ds
            LEFT JOIN source_items si ON si.source_item_id=ds.source_item_id
            LEFT JOIN connector_accounts ca ON ca.connector_id=COALESCE(si.connector_id,ds.connector_type)
            WHERE ds.connector_type=?
            ORDER BY label""", (connector_type,)).fetchall()
    labels = [row["label"] for row in rows if row["label"]]
    return ["All accounts"] + labels


def _filter_results_by_account(results, account_filter: str):
    if account_filter == "All accounts":
        return results
    filtered = []
    for result in results:
        source = repository.preferred_source(result.document_id)
        if not source:
            continue
        label = _source_account_label(source)
        if label == account_filter:
            filtered.append(result)
    return filtered


def _source_account_label(source) -> str:
    source_item_id = source["source_item_id"] if "source_item_id" in source.keys() else None
    connector_type = source["connector_type"] if "connector_type" in source.keys() else ""
    with repository.connect() as db:
        if source_item_id:
            row = db.execute("""SELECT COALESCE(ca.email_address,ca.display_name,ca.account_identifier,ca.account_id) AS label
                FROM source_items si LEFT JOIN connector_accounts ca ON ca.connector_id=si.connector_id
                WHERE si.source_item_id=?""", (source_item_id,)).fetchone()
            if row and row["label"]:
                return row["label"]
        row = db.execute("""SELECT COALESCE(email_address,display_name,account_identifier,account_id) AS label
            FROM connector_accounts ca JOIN connectors c USING(connector_id)
            WHERE c.connector_type=? LIMIT 1""", (connector_type,)).fetchone()
    return row["label"] if row and row["label"] else ""


def _display_source_label(source) -> str:
    if not source:
        return "Local"
    source_location = source["source_location"] if "source_location" in source.keys() else None
    if source_location:
        return str(source_location)
    return friendly_source(source["connector_type"] if "connector_type" in source.keys() else "local")


def _other_source_summary(document_id: str, preferred_source) -> str:
    with repository.connect() as db:
        rows = db.execute("""SELECT connector_type,source_id
            FROM document_sources
            WHERE document_id=? AND availability_status='AVAILABLE'""", (document_id,)).fetchall()
    total = len(rows)
    if total <= 1:
        return ""
    labels = sorted({friendly_source(row["connector_type"] or "local") for row in rows})
    preferred_id = preferred_source["source_id"] if preferred_source and "source_id" in preferred_source.keys() else None
    other_count = sum(1 for row in rows if row["source_id"] != preferred_id)
    return f"Also found in {other_count} other source{'s' if other_count != 1 else ''}: {', '.join(labels)}"


def _display_result_title(result, source, section_metadata: dict | None = None) -> str:
    section_metadata = section_metadata or {}
    if source and "connector_type" in source.keys() and source["connector_type"] == "gmail":
        if section_metadata.get("section_title"):
            return str(section_metadata["section_title"])
        try:
            metadata = json.loads(source["metadata_json"] or "{}")
        except Exception:
            metadata = {}
        return str(metadata.get("subject") or result.filename.removesuffix(".html").removesuffix(".htm"))
    return result.filename


def _section_metadata(result) -> dict:
    return normalize_section_metadata(result.structured_data)


def _display_result_category(source) -> str:
    if not source or "connector_type" not in source.keys() or source["connector_type"] != "gmail":
        return ""
    try:
        metadata = json.loads(source["metadata_json"] or "{}")
    except Exception:
        metadata = {}
    categories = metadata.get("matched_categories") or []
    labels = {"JOB_CAREER": "Job/Career", "FINANCIAL": "Financial"}
    return ", ".join(labels.get(str(category), str(category).replace("_", " ").title()) for category in categories)


def _display_result_location(result, section_metadata: dict | None) -> str:
    section_metadata = normalize_section_metadata(section_metadata)
    if section_metadata.get("location"):
        return str(section_metadata["location"])
    page = section_metadata.get("page_number") or section_metadata.get("page") or result.page_number
    sheet = section_metadata.get("sheet_name") or section_metadata.get("sheet") or result.sheet_name
    row_start = section_metadata.get("row_start") or result.row_start
    row_end = section_metadata.get("row_end") or result.row_end
    if page:
        return f"page {page}"
    if sheet:
        rows = f", rows {row_start}-{row_end}" if row_start and row_end else ""
        return f"sheet {sheet}{rows}"
    return ""


def _format_bytes(value: int) -> str:
    units = ["B", "KB", "MB", "GB", "TB"]
    amount = float(value or 0)
    for unit in units:
        if amount < 1024 or unit == units[-1]:
            return f"{amount:.1f} {unit}" if unit != "B" else f"{int(amount)} B"
        amount /= 1024


def render_needs_review() -> None:
    st.title("Needs Review")
    render_demo_banner()
    st.caption("Files that were not trusted for answer generation because text quality was too low.")
    with repository.connect() as db:
        rows = db.execute("""SELECT source_id,source_item_id,filename,absolute_path,connector_type,extension,processing_level,progressive_state,policy_reason,source_location
            FROM document_sources
            WHERE progressive_state IN ('LOW_CONFIDENCE','NEEDS_REVIEW','PASSWORD_REQUIRED','FAILED')
            ORDER BY filename""").fetchall()
    if not rows:
        st.success("No files need review.")
        return
    for row in rows:
        st.markdown(f"**{row['filename']}**")
        st.caption(f"{friendly_source(row['connector_type'])} | {friendly_type(row['extension'])} | {friendly_state(row['progressive_state'], row['processing_level'])}")
        reason = row["policy_reason"] or ("OCR/text quality was too low for trusted indexing." if row["progressive_state"] != "FAILED" else "Processing failed.")
        st.write(reason)
        if row["progressive_state"] == "PASSWORD_REQUIRED" and row["extension"].lower() == ".pdf":
            password = st.text_input("Password", type="password", key=f"pdf_password_{row['source_id']}")
            if st.button("Unlock & Process", key=f"unlock_pdf_{row['source_id']}", disabled=not password):
                queue_id = f"local:{row['source_id']}" if row["connector_type"] == "local" else f"{row['connector_type']}:{row['source_item_id']}"
                registry = lambda is_image: ParserRegistry(image_ocr=is_image, pdf_passwords={row["absolute_path"]: password, row["filename"]: password})
                report = process_queue_items(repository, [queue_id], embedding_provider(), processing_connectors(repository), parser_registry_factory=registry)
                item = report["items"][0] if report["items"] else {}
                if item.get("result category") == "FULLY_INDEXED":
                    st.success("PDF unlocked and processed.")
                    st.rerun()
                elif "Incorrect password" in str(item.get("reason", "")):
                    st.error("Incorrect password. Please try again.")
                else:
                    st.warning(item.get("reason") or "The PDF could not be processed.")
        with st.expander("Advanced details"):
            st.write(f"Target: {friendly_target(row['processing_level'])} ({row['processing_level']})")
            st.write(f"State: {row['progressive_state']}")
            st.write(f"Path: {public_source_path(row['absolute_path'])}")
            if row["source_location"]:
                st.write(f"Source location: {row['source_location']}")


def render_diagnostics() -> None:
    st.title("Diagnostics")
    st.caption("Technical details for debugging.")
    service = ChunkReindexService(repository, embedding_provider())
    inventory = service.inventory()
    st.subheader("Index version")
    st.write(f"Current chunker: {service.chunker.fingerprint()}")
    st.write(f"Documents requiring reindex: {inventory.requiring_reindex}")
    if st.button("Reindex outdated documents", disabled=inventory.requiring_reindex <= 0):
        with st.spinner("Rebuilding chunks and embeddings from stored parsed text..."):
            report = service.run()
        st.success(f"Reindex complete: {report['documents_migrated']} migrated, {report['documents_failed']} failed.")
        st.json({key: report[key] for key in ("documents_migrated", "documents_skipped", "documents_failed", "new_chunks", "new_embeddings", "cloud_source_bytes_downloaded")})
    with repository.connect() as db:
        failures = db.execute("SELECT job_id,job_type,status,attempt_count,last_error FROM processing_jobs WHERE status='FAILED' ORDER BY updated_at DESC LIMIT 100").fetchall()
        errors = db.execute("SELECT stage,error_type,message,source_path FROM processing_errors ORDER BY error_id DESC LIMIT 100").fetchall()
    st.dataframe([dict(row) for row in failures], use_container_width=True, hide_index=True)
    st.dataframe([dict(row) for row in errors], use_container_width=True, hide_index=True)


pages = ["Home", "Sources", "Processing", "Search", "Ask Archive", "Needs Review"]
if st.session_state.get("page_next"):
    st.session_state["page"] = st.session_state.pop("page_next")
if "page" not in st.session_state:
    st.session_state["page"] = "Home"
page = st.sidebar.radio("Navigation", pages, key="page")
with st.sidebar.expander("Advanced"):
    diagnostics = st.checkbox("Show diagnostics")

if diagnostics:
    render_diagnostics()
elif page == "Home":
    render_home()
elif page == "Sources":
    render_sources()
elif page == "Processing":
    render_processing()
elif page == "Search":
    render_search()
elif page == "Ask Archive":
    render_ask_archive()
elif page == "Needs Review":
    render_needs_review()
