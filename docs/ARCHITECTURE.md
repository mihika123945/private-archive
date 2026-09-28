# Architecture

Private Archive is a local-first document intelligence system. It separates source discovery, processing decisions, extraction, indexing, retrieval, and answering so large archives can be handled incrementally.

## Data Flow

```mermaid
flowchart LR
    A[Local Files] --> I[Ingestion]
    B[iCloud via Windows] --> I
    C[Gmail] --> I
    D[Google Drive] --> I
    E[Outlook] --> I
    F[Dropbox] --> I

    I --> Q[SQLite Metadata + Queue]
    Q --> P[Promotion / Processing Service]
    P --> X[Parsers + OCR]
    X --> DEDUP[Exact Hash Deduplication]
    DEDUP --> CHUNK[Chunking]
    CHUNK --> EMB[Embeddings]
    EMB --> FAISS[FAISS]
    CHUNK --> FTS[FTS5 / BM25]
    FAISS --> HYBRID[Hybrid Retrieval]
    FTS --> HYBRID
    HYBRID --> ASK[Search + Ask Archive]
```

## Core Components

- Connectors: Local, Gmail, Google Drive, Outlook, Dropbox, and iCloud via Windows filesystem.
- Policy engine: decides whether content should be metadata-only, text-extracted, fully indexed, ignored, or left for review.
- Promotion service: moves selected items through download/materialization, parsing/OCR, chunking, embedding, and state updates.
- Metadata repository: SQLite is the authoritative store for source records, canonical documents, jobs, parsed sections, chunks, embeddings, and migration state.
- Retrieval: combines FAISS semantic retrieval with SQLite FTS5/BM25 keyword retrieval.
- Ask Archive: deterministic local answer mode plus optional external AI bridge.

## Processing States

The system distinguishes target level from actual state.

- `DISCOVERED`
- `METADATA_INDEXED`
- `TEXT_EXTRACTED`
- `FULLY_INDEXED`
- `LOW_CONFIDENCE`
- `NEEDS_REVIEW`
- `FAILED`

This prevents the UI from implying that a file is fully indexed just because the user requested full indexing.

## OCR Quality Gate

OCR output is not blindly embedded. OCR attempts preserve provider metadata, raw text, cleaned text, confidence/quality scores, quality state, and fallback history. Low-confidence OCR remains discoverable through metadata but is blocked from trusted RAG text retrieval until reviewed or replaced by a verified transcription.

## Deduplication

Deduplication is exact-hash based. The system does not claim semantic duplicate detection.

## Retrieval

Retrieval combines:

- local embeddings
- FAISS vector search
- SQLite FTS5/BM25 keyword search
- reciprocal rank fusion
- lightweight reranking
- provenance/citation formatting

This is designed to support exact labels, filenames, row/sheet hints, and semantic questions.
