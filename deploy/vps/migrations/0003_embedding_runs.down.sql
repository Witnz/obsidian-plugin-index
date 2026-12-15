-- Rollback of 0003_embedding_runs: removes only what that migration created. Vectors, chunks, plugins, the HNSW index and all
-- roles are untouched. The dropped tables are bookkeeping (run history, coverage, calibration); `embeddings.run_id` is dropped
-- last, which loses only the run attribution, never a vector. Take the pg_dump of those tables first if the history matters.
-- Transaction: this file is self-contained (BEGIN ... COMMIT). Run it WITHOUT psql's -1/--single-transaction:
--   psql -v ON_ERROR_STOP=1 -f <file>      (an error aborts and rolls everything back; nothing is committed)
BEGIN;
SET LOCAL lock_timeout = '5s';
DROP TABLE IF EXISTS embedding_calibration;
DROP TABLE IF EXISTS embedding_coverage;
DROP TABLE IF EXISTS embedding_failures;
DROP TABLE IF EXISTS embedding_runs;
ALTER TABLE embeddings DROP COLUMN IF EXISTS run_id;
DO $$
BEGIN
    IF to_regclass('schema_migrations') IS NOT NULL THEN
        DELETE FROM schema_migrations WHERE version = 3;
        IF NOT EXISTS (SELECT 1 FROM schema_migrations) THEN
            DROP TABLE schema_migrations;               -- only if this migration was the one that created it
        END IF;
    END IF;
END $$;
COMMIT;
