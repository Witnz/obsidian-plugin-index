# Search index host (Postgres + pgvector + ingest)

Layout on the host: `/opt/obsidian-index` holds a copy of this directory. Nothing here is a secret.

| Item | Purpose |
|---|---|
| `compose.yaml` | `db` (Postgres 17 + pgvector, no host port) and `ingest` (run-once job, `profiles: [ingest]`) |
| `compose.fresh-install.yaml` | overlay for an empty data directory: also runs migration 0002 during first start |
| `schema.sql` | base schema, runs once on first start (`10-schema.sql`) |
| `migrations/NNNN_*.{up,down}.sql` | additive migrations; `up` is idempotent and transactional, `down` removes only what `up` created |
| `ingest/` | image build context. `dataset.py` and `provenance.py` are copied from `.tools/ci/` at deploy time |
| `api/docapi.py` | read-only documentation retrieval functions (see `api/README.md`) |
| `obsidian-index-ingest.{service,timer}` | systemd units (every 6 h) |
| `seed/` | one-off embedding seed tooling |

## Variables (`.env` next to `compose.yaml`, not in the repo)
- `OBSIDIAN_ENV_FILE` absolute path of a root-only env file holding `POSTGRES_PASSWORD`
- `REPO_URL` https URL of the public repository whose `data` and `corpus` branches are ingested

## Private files (never published)
- `inventory/` source-file inventory built by `.tools/ci/build_inventory.py`, mounted read-only at `/inventory`. It is metadata only (paths, drop reasons, hashes, line numbers) and is deliberately not on the public `corpus` branch yet.
- `seed/*.sqlite` embedding seed.

## Operations
- Apply a migration to a running database: `psql -v ON_ERROR_STOP=1 < migrations/0002_provenance.up.sql`. Take a `pg_dump -Fc` first and restore it into a scratch database to check it.
- Roll back: `migrations/0002_provenance.down.sql`. Chunks, embeddings and the HNSW index are never touched by 0002 or its rollback.
- Backfill provenance for already-ingested plugins: `docker compose --profile ingest run --rm ingest --provenance-only` (needs the remote branch heads to equal the ingested heads; `--dry-run` first).
- Rebuild the image after code changes: `docker compose --profile ingest build ingest`. Tag the previous image first (`docker tag obsidian-index-ingest:local obsidian-index-ingest:prev`) so a rollback is one retag.
- Check a compose change without touching running services: render old and new with `docker compose -f <file> --profile ingest config --format json` and compare per service. Do not print the `environment` section: it contains the expanded password.

## Incremental embedding (`embed`)

The ingest never embeds. New chunk hashes without a vector are embedded by a separate job that is the only holder of the embedding API credentials.

- Migration `migrations/0003_embedding_runs.up.sql` (down: `.down.sql`): run history, failures, coverage, calibration, and one nullable `embeddings.run_id` column (catalogue-only change). Each file is its own transaction: run it with `psql -v ON_ERROR_STOP=1 -f <file>`, not with `-1`. The API's read-only role gets `SELECT` on `embedding_coverage` only. `migrations/0004_embed_role_coverage_key.{up,down}.sql` keys coverage by `(ingest_seq, model_key)` and creates the `plugins_embed` role (read on `chunks`, `ingest_state`, `doc_files`, `chunk_source`; `SELECT`/`INSERT` only on `embeddings`; read/write on the bookkeeping tables). It has no password: set one out of band, then put `PGUSER=plugins_embed` and its `POSTGRES_PASSWORD` in the embed env file (required; it is read after the shared one and overrides it).
- `docker compose --profile embed run --rm embed --dry-run` reads only the database and prints the pending count, characters, estimated cost and the ordinary/working split.
- `... embed calibrate --refs 20 --repeats 3 --split-xmin <xid>` calls the API (a few cents at most), compares fresh embeddings with the stored vectors (two cohorts: rows older than the given transaction id, and rows from it on) and with each other, and stores a *proposed* calibration. `activate-calibration <id>` makes it active and pins the response model; both steps are manual.
- `... embed run --max-hashes N --max-usd X` inserts vectors only (`ON CONFLICT DO NOTHING`; never UPDATE or DELETE), ordinary documentation first and working notes last, and stops at the caps. Exit codes: 0 ok, 1 partial, 3 locked, 4 refused, 5 capped, 6 failed, 7 hard stop (unexpected deployment, model or dimensions).
- While a run is in progress it holds both the embed and the ingest advisory lock (the ingest takes its lock without waiting and exits with an error if it is held, so a timer firing during a run fails visibly and runs again at its next tick). Every returned API response is counted before it is validated, the token/USD budget is checked before every attempt including retries, and `--max-hashes` holds even with `--allow-large` (exit 5 while work remains). `AZ_URL` must be https and redirects are never followed.
- `calibrate` also holds the embed and ingest locks for its whole duration (`repeats` x `spacing`, 150 s with the defaults). A scheduled ingest that starts meanwhile exits 1 ("another ingest is running") and runs again at its next tick. `--dry-run` is accepted by `run` only; `calibrate` and `activate-calibration` reject it with exit 4 because they write. `PGUSER` and `POSTGRES_PASSWORD` must be set explicitly (the embed env file sets `PGUSER=plugins_embed`); there is no default database user, and a missing one exits 4 before any connection. A response that arrives but cannot be read (malformed body, truncated body) is charged to the budget, from its reported usage or else an estimate, before the retry. The job also refuses (exit 4) to run unless every privilege on `embeddings` that the role holds (table or column level, directly, through a role it is a member of, or through PUBLIC) is SELECT or INSERT; a superuser, the table owner and members of its owner are refused too, so the admin role is rejected and only the insert-only `plugins_embed` works. `AZ_URL` must contain `/deployments/<name>/` and `?api-version=`, and `activate-calibration` needs a positive whole-number id; both are checked before any connection and exit 4. `--dry-run` is an allowlist (only `run`); every other command rejects it with exit 4.

Caps: `--max-hashes`, `--max-tokens` and `--max-usd` (and their `EMBED_MAX_*` defaults) must be finite numbers above zero, otherwise exit 4 before any connection. A response is accepted only if it has exactly the documented shape (one parser, `parse_response`: `data` a list of one object per input with unique integer `index` 0..n-1 and an `embedding` of plain finite numbers, `usage.total_tokens` a whole number, `model` a string); anything else is retried and nothing from it is stored. Every response is charged at the usage it reports (a missing, negative, non-integer or boolean `total_tokens` is charged at the estimate and the response is retried), and the caps are checked before every request, in `run` and in `calibrate`. A single response can overshoot a cap by its own size, because the cap is checked before a request from an estimate and after it from the real count; the next request is then refused. `calibrate` validates every fresh vector (dimensions, finite, norm) and hard-stops (exit 7, no row) on an invalid one; the proposed threshold is never below its floor (0.90) and a non-finite cosine is refused. If the last or only response takes a calibration over its token or USD cap, the proposed row is still stored, marked `stored_after_cap_breach` in its `observed` JSON, and the command exits 5; `activate-calibration` shows the breach and refuses to activate such a row without `--confirm-breach` (the flag is rejected by every other command). `--allow-large` skips only the up-front refusal of a pending set above the caps; the per-run hash cap and the per-request token and USD caps still apply, so a capped run exits 5 and leaves the rest for the next run.
- Credentials: copy `embed.env.example` to a root-only file outside the repository and set `EMBED_ENV_FILE` in `.env` (optional: when unset, `up -d db` and the ingest timer are unaffected and the embed job refuses to start). `*.env` is ignored by git.

