# Private Archive

Local-first multi-source document intelligence system for private search, retrieval, OCR, and grounded Q&A across files, email, and cloud storage.

## Why This Project Exists

Personal and professional archives are rarely clean. Useful information is spread across local folders, scanned PDFs, images, Gmail, Google Drive, Outlook, Dropbox, and iCloud-synced files. Many "chat with your files" demos assume one clean folder, one account, cloud processing, and already-parsed text.

Private Archive explores a harder version of the problem: building a persistent local knowledge layer that can discover many sources, process only selected content, preserve provenance, deduplicate exact copies, and support grounded retrieval without requiring a hosted vector database or cloud LLM.

This is a portfolio / engineering project, not a hosted product offering.

## Key Features

- Metadata-first ingestion before expensive parsing/OCR/embedding
- Selective processing levels: `IGNORE`, `METADATA_ONLY`, `EXTRACT_TEXT`, `FULL_INDEX`
- Local folders, iCloud via Windows filesystem, Gmail, Google Drive, Outlook, and Dropbox connectors
- Multi-account OAuth isolation for cloud providers
- OS keyring storage for OAuth tokens
- Exact-byte/content-hash deduplication across sources
- OCR for scanned PDFs and standalone images with quality gating
- SQLite authoritative metadata store
- SQLite FTS5/BM25 keyword retrieval
- FAISS vector retrieval from locally stored embeddings
- Hybrid retrieval with reciprocal rank fusion and lightweight reranking
- Provenance tracking for files, pages, sheets, rows, emails, and attachments
- Grounded Ask Archive interface with deterministic local answering
- Optional external AI bridge for bounded, evidence-based answers
- Fresh Windows setup and package cleanliness checks
- Automated regression tests for ingestion, connectors, retrieval, answer selection, security, and fresh install flows

## Architecture

```mermaid
flowchart LR
    A[Local Files] --> I[Ingestion Layer]
    B[iCloud via Windows] --> I
    C[Gmail] --> I
    D[Google Drive] --> I
    E[Outlook] --> I
    F[Dropbox] --> I

    I --> Q[Metadata Store + Processing Queue]
    Q --> X[Extraction / OCR]
    X --> DEDUP[Exact Byte Deduplication]
    DEDUP --> META[SQLite Metadata]
    DEDUP --> EMB[Embeddings]
    EMB --> FAISS[FAISS Vector Search]
    META --> FTS[SQLite FTS5 / BM25]

    FAISS --> RET[Hybrid Retrieval / RRF]
    FTS --> RET
    RET --> SEARCH[Search]
    RET --> ASK[Ask Archive]
    ASK --> LOCAL[Local Deterministic Answer]
    ASK --> BRIDGE[Optional External AI Bridge]
```

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for more detail.

## Key Engineering Decisions

### Metadata-First Ingestion

Private Archive discovers source metadata first and postpones content download, OCR, chunking, and embedding until the user selects what should be processed. This keeps large archives safer and more controllable.

### Processing Levels

- `IGNORE`: do not process.
- `METADATA_ONLY`: store source metadata only.
- `EXTRACT_TEXT`: parse text where possible.
- `FULL_INDEX`: parse/OCR, chunk, embed, and make searchable.

### Privacy Levels

- `LOCAL_ONLY`: local processing and storage.
- `CLOUD_ALLOWED`: source may come from a cloud connector selected by the user.
- `DO_NOT_PROCESS`: explicitly excluded.

### Deduplication

Deduplication is exact-byte/content-hash based. The project does not claim semantic deduplication.

### Hybrid Retrieval

The retrieval layer combines semantic embeddings in FAISS with FTS5/BM25 keyword search, then fuses rankings with reciprocal rank fusion and lightweight reranking. This helps exact terms, filenames, row labels, and semantic matches contribute together.

### Local-First Architecture

Runtime data, metadata, indexes, embeddings, and connector state live locally. Basic search and local deterministic Ask Archive do not require an external LLM. Optional AI modes are bounded to retrieved evidence.

### Multi-Account Connector Isolation

Cloud accounts are tracked independently with account-specific connector IDs, keyring token namespaces, saved selections, sync state, and disconnect behavior.

## Ask Archive Modes

1. Local
   - Deterministic/extractive answer mode.
   - No LLM or API key required.
   - Uses retrieved local evidence and citations.

2. Use my AI subscription
   - Local retrieval bridge designed for supported developer/agent tooling.
   - Example tools include OpenAI Codex, Anthropic Claude Code, and Google Gemini developer tooling.
   - Ordinary browser chats do not automatically access localhost; a supported bridge/tooling path is required.

3. API key
   - Foundation for provider-key usage where configured.
   - Keep provider keys local and do not commit them.

## Evaluation

Evaluation results below come from different project stages and datasets. They should not be merged into a single benchmark.

| Evaluation | Result |
| --- | --- |
| Retrieval-only evaluation | Recall@1 = 0.9333, Recall@3 = 1.0000, MRR = 0.9556 |
| Blind holdout v1 | Recall@1 = 0.8214, router accuracy = 20/30, passed = 9/30, hallucinations = 2 |
| Blind holdout v1 retrieval latency | Average retrieval latency = 0.1108 s, p50 = 0.1015 s, p95 = 0.1380 s |
| Blind holdout v1 FAISS startup behavior | FAISS build count = 1 |

The holdout results intentionally include failures. They are useful because they expose realistic issues in routing, structured extraction, citation generation, no-answer logic, and small-model reasoning.

Current automated test run: `307 passed / 0 failed`.

See [docs/EVALUATION.md](docs/EVALUATION.md).

## Supported File Types

| Category | Supported |
| --- | --- |
| Documents | PDF, DOCX, TXT, Markdown, HTML/HTM, XML, RTF, PPTX |
| Structured data | CSV, TSV, XLSX, XLS, JSON |
| Images with OCR | JPG/JPEG, PNG, TIFF/TIF, BMP |
| Email files | EML |

| Deferred / not fully implemented | Notes |
| --- | --- |
| DOC, PPT, MSG, MBOX | Deferred legacy formats |
| ZIP, 7Z, TAR, GZ | Discovery/deferred; archive extraction needs safety controls |
| HEIC/HEIF | Deferred conversion dependency |
| Pages, Numbers, Keynote | Deferred iWork formats |
| MP3, WAV, M4A, MP4, MOV, AVI | Deferred media formats |

## Connectors

| Source | Method | Multi-account | Notes |
| --- | --- | --- | --- |
| Local files | Windows filesystem | Multiple roots | Originals are read-only |
| iCloud Drive | iCloud for Windows folder | Multiple roots | Treated as local filesystem |
| Gmail | Gmail API | Yes | Read-only scopes |
| Google Drive | Drive API + Picker | Yes | User-selected files/folders |
| Outlook | Microsoft Graph | Yes | Mail.Read delegated permission |
| Dropbox | Dropbox API | Yes | Metadata/content read scopes |

No real OAuth credentials are included. Use only local example templates and deployment-specific provider apps.

## Privacy & Security

- Runtime data lives locally, outside the source repo by default.
- OAuth tokens are stored through the OS keyring / Windows Credential Manager.
- OAuth tokens are not stored in SQLite.
- Credentials and `.local` config files are ignored by Git.
- Package cleanliness checks fail on runtime DBs, indexes, logs, caches, local OAuth JSON, token files, and known personal strings.
- Optional AI modes receive bounded retrieved evidence only when explicitly used.

This project avoids absolute security claims. Review and adapt it before using with sensitive production data.

## Quick Start

Windows is the primary supported development environment.

Requirements:

- Python 3.11+; Python 3.12 recommended
- Tesseract OCR for scanned PDFs/images

```powershell
git clone <your-fork-url>
cd PrivateArchive
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[connectors]"
.\run_private_archive.bat
```

Open the Streamlit URL, usually:

```text
http://localhost:8501
```

Cloud credentials are not required for the local demo. Start with `examples/demo_data` or a small folder of your own non-sensitive files.

## Public Portfolio Demo

To review the project without connecting real accounts or indexing personal files, run the synthetic public demo:

```powershell
.\run_portfolio_demo.bat
```

This starts Private Archive with `PRIVATE_ARCHIVE_DEMO_MODE=1` and a dedicated `demo_runtime/` database inside the repo. Demo mode uses synthetic Local, iCloud-style, Google Drive, Gmail, Outlook, and Dropbox records only. Live OAuth, OS keyring access, real cloud sync, Processing Queue actions, external AI, subscription bridge, and API-key modes are disabled.

Example demo questions:

- What was the total on the March invoice?
- Which recruiter asked for interview availability?
- What date is the Denver trip?
- What did the research report say about retrieval accuracy?
- Where else does this document appear?
- What is the policy renewal date?
- Which source contains the project deadline?

See [docs/PUBLIC_DEMO.md](docs/PUBLIC_DEMO.md) for details.

## Demo Data

Synthetic demo files live in [examples/demo_data](examples/demo_data). They use fake names, fake emails, and fake business content. Do not add real user data to this folder.

## Screenshots

Screenshot placeholders live in [assets/README.md](assets/README.md). Capture screenshots only with synthetic/demo data.

Suggested screenshots:

- Sources page
- Search page
- Ask Archive
- Supporting evidence/citations
- Multi-account connector UI with fake/sandbox accounts
- Fresh install health check
- Architecture diagram

## Testing

```powershell
.\.venv\Scripts\python.exe -m pytest
```

Test coverage includes:

- ingestion and source policies
- exact deduplication and idempotent processing
- local/iCloud behavior
- Gmail, Google Drive, Outlook, and Dropbox connector logic
- multi-account isolation
- OS keyring credential handling
- OCR quality gating
- retrieval and answer selection
- fresh install and package cleanliness checks

Latest run: `307 passed / 0 failed`.

## Public Setup Docs

- [Windows setup](docs/SETUP_WINDOWS.md)
- [Connectors](docs/CONNECTORS.md)
- [Architecture](docs/ARCHITECTURE.md)
- [Evaluation](docs/EVALUATION.md)
- [Privacy](docs/PRIVACY.md)

## GitHub Topics

Recommended topics:

`rag`, `information-retrieval`, `document-ai`, `ocr`, `vector-search`, `faiss`, `sqlite`, `fts5`, `oauth`, `streamlit`, `python`, `local-first`, `hybrid-search`, `gmail-api`, `microsoft-graph`, `dropbox-api`

## License

This project is publicly visible for portfolio and evaluation purposes only.

All rights are reserved. The source code may not be copied, modified,
redistributed, incorporated into another project, or used commercially
or non-commercially without explicit written permission.

See [LICENSE](LICENSE) for details.
