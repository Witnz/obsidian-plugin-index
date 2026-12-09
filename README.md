# obsidian-plugin-index

A searchable dataset of every Obsidian community plugin, built only from public information.

## What it does

1. Fetches the official community plugin registry.
2. Validates each plugin's GitHub repository in batches (GraphQL) and records README, docs and wiki availability.
3. Downloads READMEs, docs and wiki pages (not stored in this repository; they stay with their authors).
4. Cleans and chunks the text (`.tools/hygiene.py`): drops install, contributing, changelog and licence sections, non-English docs and boilerplate.
5. Builds short AI-written profile cards per plugin (`data/profiles/merged.jsonl`).
6. Scores retrieval against a hand-labelled query set (`.tools/eval/`).

## Layout

| Path | Contents |
|---|---|
| `.tools/` | pipeline scripts (Python, standard library plus a few optional packages) |
| `.tools/eval/` | labelled queries, BM25 baseline, corpus audit, pre-publish check |
| `data/` | registry snapshot, validated repo list, profile cards |
| `System/` | design notes |

The corpus of third-party READMEs and docs (`plugins/`) is rebuilt by `.tools/run_all.py` and is deliberately not committed.

## Status

Work in progress. Retrieval baseline (BM25 over chunks plus cards, 53 labelled queries): recall@10 75%, MRR 0.46. Embedding-based search is the next step.

No licence has been chosen yet, so all rights are reserved until one is added.
