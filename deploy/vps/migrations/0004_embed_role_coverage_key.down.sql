-- Rollback of 0004_embed_role_coverage_key. Revokes only what 0004 up granted, on the objects the current search_path resolves; the
-- role itself is dropped only when nothing else in the cluster still depends on it. Run WITHOUT psql's -1:  psql -v ON_ERROR_STOP=1 -f <file>
-- Refuses while two models share a sequence in embedding_coverage (the old key would be violated); nothing is deleted.
BEGIN;
SET LOCAL lock_timeout = '5s';

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM embedding_coverage GROUP BY ingest_seq HAVING count(*) > 1) THEN
        RAISE EXCEPTION 'embedding_coverage has several models for one ingest_seq; remove the extra rows first';
    END IF;
END $$;
ALTER TABLE embedding_coverage DROP CONSTRAINT IF EXISTS embedding_coverage_pkey;
ALTER TABLE embedding_coverage ADD CONSTRAINT embedding_coverage_pkey PRIMARY KEY (ingest_seq);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plugins_embed') THEN
        -- exactly what the up migration granted, by name, on the same unqualified objects (resolved through search_path)
        REVOKE SELECT ON chunks, ingest_state FROM plugins_embed;
        IF to_regclass('doc_files') IS NOT NULL THEN
            REVOKE SELECT ON doc_files FROM plugins_embed;
        END IF;
        IF to_regclass('chunk_source') IS NOT NULL THEN
            REVOKE SELECT ON chunk_source FROM plugins_embed;
        END IF;
        REVOKE SELECT, INSERT ON embeddings FROM plugins_embed;
        REVOKE SELECT, INSERT, UPDATE, DELETE ON embedding_runs, embedding_failures, embedding_coverage, embedding_calibration FROM plugins_embed;
        REVOKE USAGE ON SEQUENCE embedding_runs_run_id_seq, embedding_calibration_calib_id_seq FROM plugins_embed;
        BEGIN
            DROP ROLE plugins_embed;
        EXCEPTION WHEN dependent_objects_still_exist THEN
            RAISE NOTICE 'plugins_embed kept: it still holds privileges in another database of this cluster';
        END;
    END IF;
    IF to_regclass('schema_migrations') IS NOT NULL THEN
        DELETE FROM schema_migrations WHERE version = 4;
    END IF;
END $$;
COMMIT;
