"""Load cached embeddings (sqlite from seed_embed.py) into Postgres: embeddings(model, hash, vec halfvec(1024)).

    docker compose run --rm -v /opt/obsidian-index/seed:/seed:ro --entrypoint python ingest /app/load_vectors.py /seed/vec.sqlite MODEL

Only hashes that exist in `chunks` are loaded; rows already present are skipped, so reruns are cheap.
Builds the HNSW index at the end when it does not exist yet (after the bulk load, which is much faster).
"""
import os, sqlite3, struct, sys, time
import psycopg

DIM = 1024
SRC, MODEL = sys.argv[1], sys.argv[2]


def main():
    db = sqlite3.connect(f"file:{SRC}?mode=ro", uri=True)
    conn = psycopg.connect(host=os.environ.get("PGHOST", "db"), dbname="plugins", user="plugins_admin",
                           password=os.environ["POSTGRES_PASSWORD"], autocommit=True)
    wanted = {r[0] for r in conn.execute("SELECT DISTINCT hash FROM chunks")}
    have = {r[0] for r in conn.execute("SELECT hash FROM embeddings WHERE model = %s", (MODEL,))}
    print(f"{len(wanted)} chunk hashes, {len(have)} already embedded", flush=True)
    t0, n, batch = time.time(), 0, []

    def flush():
        with conn.transaction(), conn.cursor() as cur:
            with cur.copy("COPY embeddings (model, hash, vec) FROM STDIN") as cp:
                for h, v in batch:
                    cp.write_row((MODEL, h, "[" + ",".join(f"{x:.5g}" for x in struct.unpack(f"<{DIM}e", v)) + "]"))

    for h, v in db.execute("SELECT hash, v FROM vec"):
        if h in wanted and h not in have:
            batch.append((h, v))
            if len(batch) >= 2000:
                flush(); n += len(batch); batch = []
                if (n // 2000) % 10 == 0:
                    print(f"loaded {n} ({n / (time.time() - t0):.0f}/s)", flush=True)
    if batch:
        flush(); n += len(batch)
    print(f"loaded {n} vectors in {time.time() - t0:.0f}s", flush=True)
    missing = conn.execute("""SELECT count(DISTINCT c.hash) FROM chunks c
                              WHERE NOT EXISTS (SELECT 1 FROM embeddings e WHERE e.model = %s AND e.hash = c.hash)""", (MODEL,)).fetchone()[0]
    print(f"chunk hashes still without a {MODEL} vector: {missing}", flush=True)
    if not conn.execute("SELECT 1 FROM pg_indexes WHERE indexname = 'embeddings_hnsw'").fetchone():
        t1 = time.time()
        print("building HNSW index ...", flush=True)
        conn.execute("SET maintenance_work_mem = '1GB'")
        conn.execute("SET max_parallel_maintenance_workers = 0")   # parallel build needs more /dev/shm than the container has
        conn.execute("CREATE INDEX embeddings_hnsw ON embeddings USING hnsw (vec halfvec_cosine_ops) WITH (m = 16, ef_construction = 64)")
        print(f"index built in {time.time() - t1:.0f}s", flush=True)
    conn.execute("ANALYZE embeddings")
    conn.execute("UPDATE ingest_state SET embed_model = %s WHERE id = 1", (MODEL,))


if __name__ == "__main__":
    main()
