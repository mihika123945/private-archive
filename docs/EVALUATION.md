# Evaluation

This project used several evaluation stages. The numbers below come from different datasets and should not be combined into one benchmark.

## Retrieval-Only Evaluation

Verified retrieval-only metrics:

- Recall@1: `0.9333`
- Recall@3: `1.0000`
- MRR: `0.9556`

This run measured retrieval quality without LLM generation.

## Blind Holdout v1

Verified holdout metrics:

- Recall@1: `0.8214`
- Router accuracy: `20/30`
- Passed: `9/30`
- Hallucinations: `2`
- Average retrieval latency: `0.1108 s`
- p50 retrieval latency: `0.1015 s`
- p95 retrieval latency: `0.1380 s`
- FAISS build count: `1`

The blind holdout was intentionally harder and included routing, no-answer, structured extraction, citation, and reasoning cases. Failures were retained as useful engineering signals.

## What Was Evaluated

- document lookup
- structured lookup
- extractive facts
- complex reasoning
- no-answer behavior
- citation correctness
- routing decisions
- retrieval latency
- FAISS startup behavior

## Automated Tests

Latest test run:

```text
307 passed / 0 failed
```

Test categories include:

- ingestion
- deduplication
- connector metadata and content handling
- multi-account isolation
- keyring credential behavior
- OCR quality gating
- retrieval
- deterministic answer selection
- package cleanliness
- fresh install health checks
