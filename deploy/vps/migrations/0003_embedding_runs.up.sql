-- 0003 incremental embedding bookkeeping. Additive and idempotent. No existing row is read, rewritten or deleted:
-- the only change to an existing table is one nullable column on `embeddings` (run_id, no default, no index, no foreign key),
-- which PostgreSQL adds as a catalogue-only change (no table rewrite, HNSW index untouched). Vectors are never modified here.
-- Runs under whatever search_path the caller set; objects are created unqualified.
-- Transaction: this file is self-contained (BEGIN ... COMMIT). Run it WITHOUT psql's -1/--single-transaction:
--   psql -v ON_ERROR_STOP=1 -f <file>      (an error aborts and rolls everything back; nothing is committed)
BEGIN;
SET LOCAL lock_timeout = '5s';          -- fail fast instead of queueing behind API queries

CREATE TABLE IF NOT EXISTS schema_migrations (
    version     integer PRIMARY KEY,
    name        text NOT NULL,
    applied_at  timestamptz NOT NULL DEFAULT now()
);

-- One row per embed job run (including runs that found nothing to do).
CREATE TABLE IF NOT EXISTS embedding_runs (
    run_id          bigserial PRIMARY KEY,
    ingest_seq      integer,
    started_at      timestamptz NOT NULL DEFAULT now(),
    finished_at     timestamptz,
    status          text NOT NULL CHECK (status IN ('running','noop','completed','partial','refused','capped','failed','hardstop','aborted')),
    model_key       text NOT NULL,            -- embeddings.model written by this run
    deployment      text,                     -- Azure deployment name from the endpoint URL
    api_version     text,
    dimensions      integer,
    response_model  text,                     -- `model` field returned by the API (NULL when no call was made)
    pending_hashes  integer,
    pending_chars   bigint,
    embedded        integer NOT NULL DEFAULT 0,
    quarantined     integer NOT NULL DEFAULT 0,
    requests        integer NOT NULL DEFAULT 0,
    tokens          bigint NOT NULL DEFAULT 0,
    usd_est         numeric(10,4) NOT NULL DEFAULT 0,
    canary_n        integer,
    canary_min_cos  real,
    canary_threshold real,                    -- NULL = no active calibration (uncalibrated)
    caps            jsonb,
    warnings        jsonb NOT NULL DEFAULT '[]'::jsonb,
    error           text
);
CREATE INDEX IF NOT EXISTS embedding_runs_seq_idx ON embedding_runs (ingest_seq, run_id);

-- Hashes the API rejected or returned an unusable vector for; skipped until retry_after, then tried again.
CREATE TABLE IF NOT EXISTS embedding_failures (
    model_key       text NOT NULL,
    hash            text NOT NULL,
    error_class     text NOT NULL,
    attempts        integer NOT NULL DEFAULT 1,
    first_failed_at timestamptz NOT NULL DEFAULT now(),
    last_try_at     timestamptz NOT NULL DEFAULT now(),
    retry_after     timestamptz NOT NULL,
    run_id          bigint,
    detail          text,
    PRIMARY KEY (model_key, hash)
);

-- Embedding coverage per ingest sequence. missing_at_start keeps the first value seen for that sequence.
CREATE TABLE IF NOT EXISTS embedding_coverage (
    ingest_seq      integer PRIMARY KEY,
    ingested_at     timestamptz,
    model_key       text NOT NULL,
    chunk_rows      integer NOT NULL,
    distinct_hashes integer NOT NULL,
    missing_at_start integer NOT NULL,
    missing_after   integer NOT NULL,
    quarantined     integer NOT NULL DEFAULT 0,
    orphans         integer NOT NULL,         -- vectors whose hash no chunk uses any more; kept on purpose
    coverage_pct    numeric(7,4) NOT NULL,
    run_id          bigint,
    updated_at      timestamptz NOT NULL DEFAULT now()
);

-- Drift-check calibration: repeated embeddings of fixed reference chunks and the threshold derived from their spread.
CREATE TABLE IF NOT EXISTS embedding_calibration (
    calib_id        bigserial PRIMARY KEY,
    created_at      timestamptz NOT NULL DEFAULT now(),
    model_key       text NOT NULL,
    deployment      text NOT NULL,
    api_version     text NOT NULL,
    dimensions      integer NOT NULL,
    response_model  text,                     -- the single `model` value the API returned during calibration
    repeats         integer NOT NULL,
    reference       jsonb NOT NULL,           -- [{"hash": ..., "text": ...}] so the canary does not depend on chunk churn
    observed        jsonb NOT NULL,           -- {"vs_stored": {...}, "repeatability": {...}, ...}; threshold comes from vs_stored
    threshold       real NOT NULL,
    status          text NOT NULL CHECK (status IN ('proposed','active','retired')),
    pinned_response_model text,               -- set on activation: the expected `model` value for the run-time hard stop
    activated_at    timestamptz,
    CONSTRAINT embedding_calibration_pinned CHECK (status <> 'active' OR pinned_response_model IS NOT NULL)
);
CREATE UNIQUE INDEX IF NOT EXISTS embedding_calibration_one_active
    ON embedding_calibration (model_key, deployment, api_version, dimensions) WHERE status = 'active';

-- Which run wrote a vector, so a bad run can be reversed with one DELETE ... WHERE run_id = X. NULL for all existing rows.
ALTER TABLE embeddings ADD COLUMN IF NOT EXISTS run_id bigint;

-- Read access for the API role is limited to the coverage summary. Run history, failures (API error text) and calibration
-- references are operator data: no grant, so only plugins_admin can read them.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plugins_reader') THEN
        GRANT SELECT ON embedding_coverage TO plugins_reader;
    END IF;
END $$;

INSERT INTO schema_migrations (version, name) VALUES (3, 'embedding_runs') ON CONFLICT (version) DO NOTHING;
COMMIT;
