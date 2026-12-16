"""Pull the published dataset (git branches `data` + `corpus`) into Postgres. Idempotent; safe to rerun or kill.

Flow: ls-remote both heads -> skip if unchanged -> shallow fetch (anonymous) -> verify manifest/index/hashes ->
diff against the database -> load changed plugins in batches (one transaction per batch) -> ANALYZE -> ingest_state.
Full-text search works as soon as this has run; vectors are a separate step keyed by (model, chunk hash).
Dependencies: psycopg 3, git. Config from the environment (nothing secret is passed on the command line).
"""
import argparse, hashlib, json, os, subprocess, sys, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dataset as D
import provstore as PS
import hashstats as HS
import psycopg

REPO = os.environ["REPO_URL"]            # https URL of the public repository (data and corpus branches); set by compose from .env
WORK = os.environ.get("WORK_DIR", "/work")
BATCH = 100
LOCK_ID = 7_300_001
MAX_CHANGE = 0.25          # refuse a pull rewriting more than this share of an already-populated database
MAX_AGE_DAYS = 7
STATS = HS.Totals()        # log-only: new / reused / removed chunk hashes of this run


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def git(*args, cwd=None):
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=900,
                       env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_GLOBAL": "/dev/null"})
    if r.returncode:
        sys.exit(f"git {args[0]} failed: {r.stderr.strip()[:300]}")
    return r.stdout


def heads():
    out = git("ls-remote", REPO, "refs/heads/data", "refs/heads/corpus")
    h = {l.split("\t")[1].rsplit("/", 1)[1]: l.split("\t")[0] for l in out.splitlines() if l}
    if set(h) != {"data", "corpus"}:
        sys.exit(f"remote is missing a branch (found {sorted(h)})")
    return h


def fetch(branch, sha):
    d = os.path.join(WORK, branch)
    if not os.path.isdir(os.path.join(d, ".git")):
        os.makedirs(d, exist_ok=True)
        git("init", "-q", cwd=d)
    git("fetch", "-q", "--depth", "1", REPO, f"+refs/heads/{branch}:refs/remotes/origin/{branch}", cwd=d)
    got = git("rev-parse", f"origin/{branch}", cwd=d).strip()
    if got != sha:
        sys.exit(f"{branch} moved during fetch ({sha[:8]} -> {got[:8]}); rerun")
    git("checkout", "-q", "-f", "--detach", f"origin/{branch}", cwd=d)
    git("clean", "-q", "-fdx", cwd=d)
    return d


def card_text(c):
    def items(v):
        if isinstance(v, str):
            return [v]
        return [x if isinstance(x, str) else json.dumps(x, ensure_ascii=False) for x in (v or [])]
    parts = [str(c.get("summary") or "").strip()]
    for label, key in (("Features", "features"), ("Use cases", "use_cases")):
        v = items(c.get(key))
        if v:
            parts.append(f"{label}: " + "; ".join(v))
    return "\n".join(p for p in parts if p)


def clean(s):
    return s.replace("\x00", "") if isinstance(s, str) else s


def sha(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def load_cards(data_dir):
    cards = {}
    p = os.path.join(data_dir, "profiles", "merged.jsonl")
    with open(p, encoding="utf-8") as f:
        for line in f:
            if line.strip():
                c = json.loads(line)
                if c.get("id"):
                    cards[c["id"]] = c
    return cards


def find_inventory(explicit, corpus_dir):
    """Source-file inventory location: explicit/--inventory-dir/INVENTORY_DIR, else the corpus branch's inventory/, else the
    privately seeded copy mounted at /inventory. A plugin without any inventory keeps chunk-derived provenance only."""
    for d in (explicit, os.path.join(corpus_dir, "inventory"), "/inventory"):
        if d and os.path.isdir(d):
            return d
    return None


def sync_provenance(conn, data_dir, corpus_dir, inv_dir, dry_run):
    """Bring provenance tables in line with the ingested chunks. Plugins are picked when they have no plugin_source row, when
    the chunk_source count differs from the chunk count, or when their inventory sha changed. Chunks/embeddings are not touched."""
    if not conn.execute("SELECT to_regclass('chunk_source') IS NOT NULL").fetchone()[0]:
        log("provenance tables not present (apply migrations/0002_provenance.up.sql first)")
        return
    inv_dir = find_inventory(inv_dir, corpus_dir)
    repos = {e["id"]: e for e in D.load_json(os.path.join(data_dir, "repos.json"), [])}
    idx = D.load_json(os.path.join(corpus_dir, "index.json"))
    rows = conn.execute("""
        SELECT p.id, s.inventory_sha, coalesce(c.n, 0), coalesce(x.n, 0), s.plugin_id IS NOT NULL
        FROM plugins p
        LEFT JOIN plugin_source s ON s.plugin_id = p.id
        LEFT JOIN (SELECT plugin_id, count(*) n FROM chunks WHERE kind = 'chunk' GROUP BY 1) c ON c.plugin_id = p.id
        LEFT JOIN (SELECT plugin_id, count(*) n FROM chunk_source GROUP BY 1) x ON x.plugin_id = p.id""").fetchall()
    todo = []
    for pid, sha, nc, nx, has_src in rows:
        inv_sha = None
        if inv_dir:
            _, inv_sha = PS.read_inventory(inv_dir, pid)
        if not has_src or nc != nx or (sha or None) != (inv_sha or None):
            todo.append(pid)
    log(f"provenance: {len(todo)} of {len(rows)} plugins need (re)writing" + (" (dry run)" if dry_run else ""))
    if dry_run:
        return
    stats, t0 = {"files": 0, "chunks": 0, "excluded": 0}, time.time()
    for i in range(0, len(todo), BATCH):
        with conn.transaction(), conn.cursor() as cur:
            for pid in todo[i:i + BATCH]:
                chunks = []
                if pid in (idx or {}).get("plugins", {}):
                    _m, chunks = D.parse_plugin(D.read_plugin_bytes(os.path.join(corpus_dir, *D.plugin_path(pid).split("/"))))
                inv, inv_sha = PS.read_inventory(inv_dir, pid)
                r = PS.write(cur, pid, chunks, inv, inv_sha, repos.get(pid) or {})
                for k in stats:
                    stats[k] += r[k]
        log(f"provenance {min(i + BATCH, len(todo))}/{len(todo)} ({time.time() - t0:.0f}s)")
    log(f"provenance written: {stats}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="ingest even when both branch heads are unchanged")
    ap.add_argument("--allow-large", action="store_true", help="allow a pull that rewrites a large share of the database")
    ap.add_argument("--dry-run", action="store_true", help="fetch and diff, write nothing")
    ap.add_argument("--provenance-only", action="store_true",
                    help="only (re)write provenance tables from the already-ingested corpus; chunks and embeddings are not touched")
    ap.add_argument("--inventory-dir", default=os.environ.get("INVENTORY_DIR"),
                    help="source-file inventory (default: <corpus checkout>/inventory when present)")
    a = ap.parse_args()

    conn = psycopg.connect(host=os.environ.get("PGHOST", "db"), dbname=os.environ.get("PGDATABASE", "plugins"),
                           user=os.environ.get("PGUSER", "plugins_admin"), password=os.environ["POSTGRES_PASSWORD"],
                           autocommit=True)
    if not conn.execute("SELECT pg_try_advisory_lock(%s)", (LOCK_ID,)).fetchone()[0]:
        sys.exit("another ingest is running")

    h = heads()
    st = conn.execute("SELECT seq, data_head, corpus_head FROM ingest_state WHERE id = 1").fetchone()
    if a.provenance_only:
        if not st or (st[1], st[2]) != (h["data"], h["corpus"]):
            sys.exit("provenance-only needs the remote heads to equal the ingested heads (run a normal ingest first)")
        sync_provenance(conn, fetch("data", h["data"]), fetch("corpus", h["corpus"]), a.inventory_dir, a.dry_run)
        return
    if st and (st[1], st[2]) == (h["data"], h["corpus"]) and not a.force:
        log(f"no change (seq {st[0]}, data {h['data'][:8]}, corpus {h['corpus'][:8]})")
        return
    data_dir, corpus_dir = fetch("data", h["data"]), fetch("corpus", h["corpus"])

    man = D.load_json(os.path.join(data_dir, "manifest.json"))
    idx = D.load_json(os.path.join(corpus_dir, "index.json"))
    if not man or not idx:
        sys.exit("manifest.json or index.json missing")
    for name, d in (("manifest", man), ("index", idx)):
        if d.get("schema_version") != D.SCHEMA_VERSION:
            sys.exit(f"{name} schema_version {d.get('schema_version')} not supported (expected {D.SCHEMA_VERSION})")
    if man["seq"] != idx["seq"]:
        sys.exit(f"seq mismatch: data {man['seq']} vs corpus {idx['seq']} (publish in progress, retry later)")
    if st and man["seq"] < st[0]:
        sys.exit(f"remote seq {man['seq']} is older than ingested seq {st[0]}; refusing to go backwards")
    age = (time.time() - time.mktime(time.strptime(man["generatedAt"], "%Y-%m-%dT%H:%M:%SZ")) + time.timezone) / 86400
    if age > MAX_AGE_DAYS:
        log(f"WARNING: dataset is {age:.1f} days old (refresh pipeline stalled?)")
    for rel in ("profiles/merged.jsonl", "repos.json"):
        f = man["files"].get(rel)
        if not f or D.sha256(open(os.path.join(data_dir, *rel.split("/")), "rb").read()) != f["sha256"]:
            sys.exit(f"data file {rel} missing or hash mismatch")

    cards = load_cards(data_dir)
    repos = {e["id"]: e for e in D.load_json(os.path.join(data_dir, "repos.json"), [])}
    excluded, delisted = set(man.get("excluded") or []), set(man.get("delisted") or [])
    wanted = (set(idx["plugins"]) | set(cards)) - excluded

    has_prov = conn.execute("SELECT to_regclass('chunk_source') IS NOT NULL").fetchone()[0]
    inv_dir = find_inventory(a.inventory_dir, corpus_dir)
    db = {r[0]: (r[1], r[2], r[3]) for r in conn.execute("SELECT id, content_hash, card, delisted FROM plugins")}
    todo = sorted(pid for pid in wanted
                  if pid not in db
                  or db[pid][0] != (idx["plugins"].get(pid) or {}).get("sha", "")
                  or db[pid][1] != cards.get(pid)
                  or db[pid][2] != (pid in delisted))
    gone = sorted(set(db) - wanted)
    log(f"seq {man['seq']}: {len(wanted)} plugins wanted, {len(todo)} to load, {len(gone)} to remove "
        f"(db has {len(db)}; counts {man['counts']})")
    if db and (len(todo) + len(gone)) > max(50, MAX_CHANGE * len(db)) and not a.allow_large:
        sys.exit(f"refusing: {len(todo) + len(gone)} changes is more than {MAX_CHANGE:.0%} of {len(db)} plugins (--allow-large)")
    if a.dry_run:
        return

    def load(cur, pid):
        meta, chunks, content_hash = {}, [], ""
        e = idx["plugins"].get(pid)
        if e:
            raw = D.read_plugin_bytes(os.path.join(corpus_dir, *D.plugin_path(pid).split("/")))
            content_hash = D.sha256(raw)
            if content_hash != e["sha"]:
                sys.exit(f"{pid}: corpus file hash does not match index.json")
            meta, chunks = D.parse_plugin(raw)
        card = cards.get(pid)
        repo = meta.get("repo") or (repos.get(pid) or {}).get("canonical") or (repos.get(pid) or {}).get("repo")
        lic = meta.get("license") or (repos.get(pid) or {}).get("license")
        cur.execute("""INSERT INTO plugins (id, repo, license, content_hash, delisted, card, seq, updated_at)
                       VALUES (%s,%s,%s,%s,%s,%s,%s, now())
                       ON CONFLICT (id) DO UPDATE SET repo=EXCLUDED.repo, license=EXCLUDED.license,
                         content_hash=EXCLUDED.content_hash, delisted=EXCLUDED.delisted, card=EXCLUDED.card,
                         seq=EXCLUDED.seq, updated_at=now()""",
                    (pid, repo, lic, content_hash, pid in delisted, json.dumps(card) if card else None, man["seq"]))
        old_hashes = [r[0] for r in cur.execute("SELECT hash FROM chunks WHERE plugin_id = %s", (pid,))]
        cur.execute("DELETE FROM chunks WHERE plugin_id = %s", (pid,))
        rows, ordn = [], 0
        ct = card_text(card) if card else ""
        if ct:
            rows.append((pid, 0, "card", None, clean(ct), sha(ct)))
        for c in chunks:
            ordn += 1
            t = clean(c["text"])
            rows.append((pid, ordn, "chunk", clean(c.get("heading")), t, sha(t)))
        try:
            STATS.add(old_hashes, [r[5] for r in rows])
        except Exception:
            pass                             # log-only counters
        with cur.copy("COPY chunks (plugin_id, ord, kind, heading, text, hash) FROM STDIN") as cp:
            for r in rows:
                cp.write_row(r)
        if has_prov:                                   # same transaction: chunks and their provenance never disagree
            inv, inv_sha = PS.read_inventory(inv_dir, pid)
            PS.write(cur, pid, chunks, inv, inv_sha, repos.get(pid) or {})

    t0, done = time.time(), 0
    for i in range(0, len(todo), BATCH):
        with conn.transaction(), conn.cursor() as cur:
            for pid in todo[i:i + BATCH]:
                load(cur, pid)
        done += len(todo[i:i + BATCH])
        if (i // BATCH) % 10 == 0 or done == len(todo):
            log(f"loaded {done}/{len(todo)} ({done / max(time.time() - t0, 1e-9):.0f}/s)")
    for i in range(0, len(gone), 500):
        conn.execute("DELETE FROM plugins WHERE id = ANY(%s)", (gone[i:i + 500],))

    if has_prov:
        sync_provenance(conn, data_dir, corpus_dir, a.inventory_dir, False)
    conn.execute("ANALYZE plugins")
    conn.execute("ANALYZE chunks")
    conn.execute("""INSERT INTO ingest_state (id, seq, data_head, corpus_head, ingested_at) VALUES (1,%s,%s,%s, now())
                    ON CONFLICT (id) DO UPDATE SET seq=EXCLUDED.seq, data_head=EXCLUDED.data_head,
                      corpus_head=EXCLUDED.corpus_head, ingested_at=now()""", (man["seq"], h["data"], h["corpus"]))
    n = conn.execute("SELECT count(*), count(DISTINCT hash) FROM chunks").fetchone()
    missing = conn.execute("""SELECT count(DISTINCT c.hash) FROM chunks c
                              WHERE NOT EXISTS (SELECT 1 FROM embeddings e WHERE e.hash = c.hash)""").fetchone()[0]
    try:                                     # log-only: nothing in here may change the outcome or exit code of the ingest
        log(STATS.summary(lambda hs: conn.execute("SELECT count(DISTINCT hash) FROM embeddings WHERE hash = ANY(%s)", (hs,)).fetchone()[0]))
    except Exception as e:
        log(f"hash statistics skipped: {type(e).__name__}")
    log(f"done: {n[0]} chunks ({n[1]} distinct), {missing} distinct hashes without any embedding, {time.time() - t0:.0f}s")


if __name__ == "__main__":
    main()
