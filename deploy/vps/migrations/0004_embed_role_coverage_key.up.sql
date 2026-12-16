-- 0004 coverage keyed by (ingest_seq, model_key), and a least-privilege role for the embed job. Additive; applied after 0003.
-- No vector, chunk or existing coverage value is read or rewritten. Run it WITHOUT psql's -1 (the file is its own transaction):
--   psql -v ON_ERROR_STOP=1 -f <file>
BEGIN;
SET LOCAL lock_timeout = '5s';

-- Two models run against the same ingest sequence must not overwrite each other's coverage row.
ALTER TABLE embedding_coverage DROP CONSTRAINT IF EXISTS embedding_coverage_pkey;
ALTER TABLE embedding_coverage ADD CONSTRAINT embedding_coverage_pkey PRIMARY KEY (ingest_seq, model_key);

-- plugins_embed: what embed.py needs and nothing more. No password here; set it out of band before use
-- (ALTER ROLE plugins_embed PASSWORD ...). INSERT-only on embeddings: no UPDATE, DELETE or TRUNCATE, so a bug or a
-- compromised credential cannot rewrite or remove a stored vector. Reversing a run (DELETE ... WHERE run_id = X) stays an
-- admin action.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plugins_embed') THEN
        CREATE ROLE plugins_embed LOGIN CONNECTION LIMIT 2;
    END IF;
END $$;

GRANT SELECT ON chunks, ingest_state TO plugins_embed;
DO $$
BEGIN
    IF to_regclass('doc_files') IS NOT NULL THEN
        GRANT SELECT ON doc_files TO plugins_embed;
    END IF;
    IF to_regclass('chunk_source') IS NOT NULL THEN
        GRANT SELECT ON chunk_source TO plugins_embed;
    END IF;
END $$;
GRANT SELECT, INSERT ON embeddings TO plugins_embed;          -- SELECT: pending set, canary vectors; INSERT: new vectors only
GRANT SELECT, INSERT, UPDATE, DELETE ON embedding_runs, embedding_failures, embedding_coverage, embedding_calibration TO plugins_embed;
GRANT USAGE ON SEQUENCE embedding_runs_run_id_seq, embedding_calibration_calib_id_seq TO plugins_embed;

INSERT INTO schema_migrations (version, name) VALUES (4, 'embed_role_coverage_key') ON CONFLICT (version) DO NOTHING;
COMMIT;
