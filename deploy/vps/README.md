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
