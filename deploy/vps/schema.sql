-- obsidian-index schema. Runs once on first start of an empty data directory (docker-entrypoint-initdb.d).
-- Embeddings are keyed by (model, chunk hash): changing the embedding model adds rows, never overwrites,
-- and an unchanged chunk is never embedded twice.
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE plugins (
    id            text PRIMARY KEY,
    repo          text,
    license       text,
    content_hash  text NOT NULL,            -- sha256 of the plugin's corpus file at ingest time
    delisted      boolean NOT NULL DEFAULT false,
    card          jsonb,                    -- profile card (summary, features, use_cases, model ...)
    seq           integer NOT NULL,         -- manifest seq that last touched the plugin
    updated_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE chunks (
    plugin_id  text NOT NULL REFERENCES plugins(id) ON DELETE CASCADE,
    ord        integer NOT NULL,            -- 0 = the plugin card text, 1.. = document chunks in order
    kind       text NOT NULL,               -- 'card' | 'chunk'
    heading    text,
    text       text NOT NULL,
    hash       text NOT NULL,               -- sha256 of the embedded text; key into embeddings
    tsv        tsvector GENERATED ALWAYS AS (
                   setweight(to_tsvector('english', coalesce(heading, '')), 'B') ||
                   setweight(to_tsvector('english', text), 'C')) STORED,
    PRIMARY KEY (plugin_id, ord)
);
CREATE INDEX chunks_tsv_idx ON chunks USING gin (tsv);
CREATE INDEX chunks_hash_idx ON chunks (hash);

CREATE TABLE embeddings (
    model  text NOT NULL,                   -- e.g. 'mistral-embed'
    hash   text NOT NULL,
    vec    halfvec(1024) NOT NULL,
    PRIMARY KEY (model, hash)
);
-- The HNSW index is created after the seed load (building it on an empty table and then inserting 444k rows is slower):
--   CREATE INDEX embeddings_hnsw ON embeddings USING hnsw (vec halfvec_cosine_ops) WITH (m = 16, ef_construction = 64);

CREATE TABLE ingest_state (
    id             integer PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    seq            integer NOT NULL,
    data_head      text,
    corpus_head    text,
    embed_model    text,
    ingested_at    timestamptz NOT NULL DEFAULT now()
);

-- Least privilege: the query service gets read-only access. Passwords are set by the deploy script, not here.
CREATE ROLE plugins_reader NOLOGIN;
GRANT SELECT ON plugins, chunks, embeddings, ingest_state TO plugins_reader;
CREATE ROLE plugins_api LOGIN INHERIT IN ROLE plugins_reader;
