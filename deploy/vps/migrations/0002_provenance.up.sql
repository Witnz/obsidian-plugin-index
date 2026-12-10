-- 0002 provenance + documentation metadata. Additive and idempotent: no existing table, column, index or role grant is
-- touched, so discovery queries (chunks / embeddings / plugins) and the HNSW index are unaffected. Embeddings are never
-- read or written here. Source preservation (what exists) is kept apart from embedding eligibility (what was embedded):
-- `chunks` stays the embedded set; doc_files / excluded_chunks describe everything that was fetched.
-- Runs under whatever search_path the caller set (the validation run uses a scratch schema); objects are created unqualified.
BEGIN;

CREATE TABLE IF NOT EXISTS schema_migrations (
    version     integer PRIMARY KEY,
    name        text NOT NULL,
    applied_at  timestamptz NOT NULL DEFAULT now()
);

-- Plugin identity: ids, display names, owner/repo and repo names, normalised (lower-case, alphanumerics only).
CREATE TABLE IF NOT EXISTS plugin_alias (
    plugin_id   text NOT NULL REFERENCES plugins(id) ON DELETE CASCADE,
    kind        text NOT NULL CHECK (kind IN ('id', 'name', 'repo', 'repo_name')),
    alias       text NOT NULL,
    alias_norm  text NOT NULL,
    PRIMARY KEY (plugin_id, kind, alias_norm)
);
CREATE INDEX IF NOT EXISTS plugin_alias_norm_idx ON plugin_alias (alias_norm);

-- What the source scope was for a plugin and when/at which commit it was retrieved (NULL = not recorded).
CREATE TABLE IF NOT EXISTS plugin_source (
    plugin_id        text PRIMARY KEY REFERENCES plugins(id) ON DELETE CASCADE,
    repo             text,
    docs_dir         text,                 -- the single docs folder that is fetched (NULL = none)
    has_docs         boolean NOT NULL DEFAULT false,
    has_wiki         boolean NOT NULL DEFAULT false,
    docs_commit      text,
    wiki_commit      text,
    pushed_at        timestamptz,          -- last push of the repo content at fetch time
    retrieved_at     timestamptz,
    retrieved_basis  text,                 -- 'file_mtime' (backfill) | 'fetch' (recorded by the pipeline)
    at_file_cap      boolean NOT NULL DEFAULT false,   -- the downloader's per-source file cap was reached: files may be missing
    limits           jsonb,
    inventory_status text NOT NULL DEFAULT 'absent' CHECK (inventory_status IN ('verified', 'unverified', 'absent')),
    inventory_sha    text,
    updated_at       timestamptz NOT NULL DEFAULT now()
);

-- Every fetched documentation file, indexed or not.
CREATE TABLE IF NOT EXISTS doc_files (
    file_id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    plugin_id       text NOT NULL REFERENCES plugins(id) ON DELETE CASCADE,
    path            text NOT NULL,         -- relative to the plugin's source folder, as in the corpus (README name, docs/..., wiki/...)
    source          text NOT NULL CHECK (source IN ('readme', 'docs', 'wiki')),
    file_ord        integer NOT NULL,      -- builder walk order (readme, wiki, docs; then path); matches chunk order
    doc_class       text NOT NULL CHECK (doc_class IN ('user', 'developer', 'release', 'meta')),
    title           text,
    chars           integer,
    lines           integer,
    raw_sha256      text,
    truncated       boolean NOT NULL DEFAULT false,    -- longer than the 400,000-character read limit: the tail was never chunked
    chunks_total    integer,
    chunks_indexed  integer NOT NULL DEFAULT 0,
    embed_status    text NOT NULL CHECK (embed_status IN ('indexed', 'partial', 'excluded', 'unknown')),
    excluded        jsonb NOT NULL DEFAULT '{}'::jsonb, -- {reason: chunk count}
    UNIQUE (plugin_id, path)
);
CREATE INDEX IF NOT EXISTS doc_files_plugin_idx ON doc_files (plugin_id, file_ord);

-- Chunk -> file relationship for the embedded chunks (one row per chunks row with kind = 'chunk').
CREATE TABLE IF NOT EXISTS chunk_source (
    plugin_id       text NOT NULL,
    ord             integer NOT NULL,
    file_id         bigint NOT NULL REFERENCES doc_files(file_id) ON DELETE CASCADE,
    n               integer NOT NULL,      -- chunk number inside the file before exclusions (gaps = excluded chunks)
    heading_path    text[] NOT NULL DEFAULT '{}',
    heading_line    integer,
    line_start      integer,               -- only when verified against the raw file; NULL otherwise
    line_end        integer,
    lines_verified  boolean NOT NULL DEFAULT false,
    PRIMARY KEY (plugin_id, ord),
    FOREIGN KEY (plugin_id, ord) REFERENCES chunks (plugin_id, ord) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS chunk_source_file_idx ON chunk_source (file_id, n);

-- Chunks that exist in the source but were not embedded (hygiene), with the reason. Text is optional (private seed only).
CREATE TABLE IF NOT EXISTS excluded_chunks (
    file_id       bigint NOT NULL REFERENCES doc_files(file_id) ON DELETE CASCADE,
    n             integer NOT NULL,
    heading_path  text[] NOT NULL DEFAULT '{}',
    kind          text,
    reason        text NOT NULL,
    chars         integer,
    text_sha256   text,
    text          text,
    PRIMARY KEY (file_id, n)
);

-- Convenience join for the documentation API; plain view, no storage.
CREATE OR REPLACE VIEW doc_chunks AS
SELECT s.plugin_id, s.ord, f.file_id, f.path, f.source, f.doc_class, f.file_ord, s.n, s.heading_path,
       s.heading_line, s.line_start, s.line_end, s.lines_verified, c.text, c.hash
FROM chunk_source s
JOIN doc_files f ON f.file_id = s.file_id
JOIN chunks c ON c.plugin_id = s.plugin_id AND c.ord = s.ord;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plugins_reader') THEN
        GRANT SELECT ON schema_migrations, plugin_alias, plugin_source, doc_files, chunk_source, excluded_chunks, doc_chunks TO plugins_reader;
    END IF;
END $$;

INSERT INTO schema_migrations (version, name) VALUES (2, 'provenance') ON CONFLICT (version) DO NOTHING;
COMMIT;
