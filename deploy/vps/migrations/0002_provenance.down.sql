-- Rollback of 0002_provenance: removes only the objects that migration created, in dependency order. Existing tables
-- (plugins, chunks, embeddings, ingest_state), the HNSW index and all roles are untouched. Data in the dropped tables is
-- derived (rebuildable from the corpus branch + inventory), so no backup is required; nothing else references them.
BEGIN;
DROP VIEW IF EXISTS doc_chunks;
DROP TABLE IF EXISTS excluded_chunks;
DROP TABLE IF EXISTS chunk_source;
DROP TABLE IF EXISTS doc_files;
DROP TABLE IF EXISTS plugin_source;
DROP TABLE IF EXISTS plugin_alias;
DELETE FROM schema_migrations WHERE version = 2;
-- schema_migrations itself is kept (it may record later migrations); drop it only when empty.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM schema_migrations) THEN
        DROP TABLE schema_migrations;
    END IF;
END $$;
COMMIT;
