# Search design: AI-queryable plugin registry

Status: design plus local prototype (2026-12-09). Nothing here is deployed.
"Measured" means measured in the prototype. Everything else is an assumption.

## Goal

Answer natural-language and filtered questions over all Obsidian community plugins
("which plugin does X", "needs no API key and works on mobile"), for an AI client over
MCP and for the user. Free to run. Updates itself from the source registry.

## Decision

| Layer | Choice | Why |
|---|---|---|
| Pipeline and schedule | GitHub Actions (or a server cron) | native GitHub API, incremental diff of the registry |
| Source of truth | GitHub repo: code, cards (`merged.jsonl`), rubrics | small, diffable |
| Vector and keyword store | **Postgres + pgvector** on a small ARM VPS, one database per purpose (`plugins`, later `vault`) | SQL hybrid search, mature, arm64 images exist |
| Edge | Cloudflare: custom API hostname + Access + thin Worker | already built for `/summarize/v1` |
| Summaries of new plugins | existing model-gateway (batches of about 3) | free tiers |

Not chosen: Vectorize (5M stored dimensions free, cards-only), D1 as a vector store (no index),
sqlite-vec and LanceDB (pre-1.0; LanceDB has recent data-correctness bugs), Oracle Autonomous DB
(second vendor, REST hop). Qdrant remains a valid swap-in; only the query service changes.

## Corpus size (measured)

- Text: 460 MB in 58,090 markdown/text files (READMEs 85 MB, docs+wiki 374 MB).
- **Full corpus chunked (heading-aware, target 1200 chars, 150 overlap, merge tiny): 650,171 chunks,
  average 633 chars.** An earlier 300-plugin sample extrapolated to about 560k; the heavy tail
  (median 14, p99 1,085, max 1,708 chunks per plugin) made that 14% low. Docs dominate.
- Vectors at 384 dimensions: 476 MB as float16 (`vectors.npy`), about 1 GB as float32 in Postgres
  before index overhead; chunk text and metadata 559 MB as jsonl.

## Data model

```sql
plugins (id text PK, name, author, description, repo, stars int, pushed_at timestamptz,
         api_key text,            -- required | optional | none
         needs_other_plugins bool, readme_quality text, desktop_only bool,
         summary text, features jsonb, use_cases jsonb, card_embedding vector(384))
chunks  (id bigserial PK, plugin_id text FK, source text,   -- readme | docs | wiki
         path text, heading text, body text, content_hash text,
         tsv tsvector GENERATED (to_tsvector('english', heading || ' ' || body)),
         embedding vector(384))
-- indexes: HNSW (cosine) on chunks.embedding and plugins.card_embedding, GIN on chunks.tsv,
--          btree on chunks.plugin_id and plugins filter columns
```

- **Cards table** answers structured questions (key required, desktop-only) with SQL filters, which
  chunk search answers badly (measured: a generic "needs an API key" query returned noise).
- **Chunks table** answers detail questions that a six-feature card dropped.
- Query = filter on `plugins`, then hybrid retrieval on `chunks` restricted to the surviving ids.

## Chunking rules

Split on markdown headings, keep the heading path as `heading`, pack paragraphs to about 1,200
characters, 150 character overlap, merge chunks under 250 characters into the previous one in the
same section, cap files at 400 KB. Embed `heading + body` truncated to 2,000 characters.
Store `content_hash` so an unchanged chunk is never re-embedded.

## Hybrid retrieval

Reciprocal rank fusion (k=60) of the top 50 by cosine distance and the top 50 by `ts_rank_cd`
over `websearch_to_tsquery`. Prototype SQL is in the scratchpad `proto.py` (the `HYBRID` query).
Measured on 3,124 chunks: embed query 15 to 37 ms, SQL 35 to 89 ms. Not meaningful at 560k; re-measure.

## Embedding model

Prototype: `BAAI/bge-small-en-v1.5` (384 dimensions) through `fastembed` (ONNX, CPU).
**Measured:**
- Laptop CPU in WSL2 (`fastembed` ONNX): only 3 to 5 chunks/s regardless of batch size or
  thread count; cause not found. Not usable for a bulk load (30+ hours for 650k chunks).
- GPU on a desktop workstation (RTX 4070 Ti 12 GB, torch 2.11 cu128, `sentence-transformers` 6.3,
  fp16, max_seq_length 256, batch 256): **2,555 chunks/s; all 650,171 chunks in 254 s.**
  Output on that host: `vectors.npy` (float16, normalised) and `chunks.jsonl`, same order.
- Consequence: the bulk build and any re-embed (model change) are a few minutes on the desktop.
  The nightly delta (a few plugins) is small enough for any CPU, including the VPS, but the query
  side still needs the same model at query time (Worker via Workers AI, or the query service on the VPS).
Non-Latin READMEs (about 856 plugins) argue for a multilingual model; with GPU speed that is now
cheap to test (more dimensions or a larger model).
Not yet done: loading these vectors into Postgres and re-running the retrieval test at 650k scale.

## Pipeline integration

New stage after `merge_profiles.py` in `run_all.py`:
1. For each plugin whose `sourceHash` changed or that is new: re-chunk, diff on `content_hash`,
   embed only new chunks, delete vanished chunks.
2. Upsert the `plugins` row from `merged.jsonl`, embed the card text.
3. `ANALYZE`; HNSW needs no rebuild on upsert.
The nightly delta is a few plugins, so embedding cost is only a problem for the first build.

## Deployment on the VPS

- Container: pin an exact tag, for example `pgvector/pgvector:1.0.0-pg17-bookworm` (multi-arch,
  arm64 verified from the Docker Hub manifest, not run on the VPS). Bind to the Docker network only.
- Query service: small HTTP service next to it; exposed through the existing tunnel and Access
  (service token), path `/search/v1`; the Worker at `/mcp` proxies to it.
- Backups: `pg_dump` to the existing bucket on the existing backup schedule.
- Secrets in a password manager, as with the gateway. Nothing unauthenticated is public.

## Vault vectors (later)

Same Postgres, separate database `vault`, separate role, no public path. Embeddings can leak note
content, so the vault index is never exposed through the public `/search` path.

## Prototype results (local, WSL Debian 13, Postgres 17.12, pgvector 0.8.0)

- 200 random plugins capped at 30 chunks each: 3,124 chunks from 196 plugins, 18 MB with indexes.
- Queries on that sample returned sensible top hits for calendar sync, Mermaid/PlantUML and
  local-LLM questions. A generic key-requirement question returned noise (use `plugins.api_key`).
- Not tested: 560k-chunk latency, HNSW build time and memory at scale, multilingual quality,
  recall against a labelled query set, the Windows route (see below).

## Local environment notes

- Windows mise Postgres 19.0 and 18.7 (conda builds) do not load the conda-forge pgvector 0.8.6 DLL
  ("specified procedure could not be found"), so the prototype ran in Debian WSL (apt: 17.12 and
  pgvector 0.8.0). Postgres in WSL needed `listen_addresses=''` (unix socket only).
- `mise install postgres@18.7` was run and left installed; pgvector files added to it were removed.

## Open decisions

1. Embedding model (bge-small English vs a multilingual model); bulk embedding runs on the desktop GPU.
2. Public or private repo, and licence check before putting README text in public storage.
3. Postgres 17 or 18 for the container.
4. Whether to add chunk-level FTS languages beyond English.
