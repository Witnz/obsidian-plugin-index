"""Embed every distinct chunk text once and cache the vector by chunk hash (resumable, spend-capped).

    AZ_URL=<embeddings endpoint> AZ_KEY=<key> python seed_embed.py chunks.csv.gz cache.sqlite [--max-usd 20]

Input: csv.gz of (hash, text) rows. Cache: sqlite table vec(hash PRIMARY KEY, v BLOB float16[1024]).
Rerunning skips hashes already cached, so a crash or Ctrl-C loses at most the in-flight batches.
The key comes from the environment only and is never logged.
"""
import argparse, csv, gzip, json, sqlite3, sys, threading, time, urllib.error, urllib.request
from concurrent.futures import ThreadPoolExecutor
import os
import struct

csv.field_size_limit(10 ** 9)
PRICE_PER_M = 0.13            # text-embedding-3-large, GlobalStandard list price (USD per 1M tokens)
DIM = 1024
MAX_CHARS = 20000             # ~5k tokens, far below the 8191-token input limit


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("cache")
    ap.add_argument("--max-usd", type=float, default=20.0)
    ap.add_argument("--batch", type=int, default=96)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--limit", type=int, default=0, help="stop after N new embeddings (test)")
    a = ap.parse_args()
    url, key = os.environ["AZ_URL"], os.environ["AZ_KEY"]

    db = sqlite3.connect(a.cache, check_same_thread=False)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE IF NOT EXISTS vec (hash TEXT PRIMARY KEY, v BLOB NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS spend (id INTEGER PRIMARY KEY CHECK (id=1), tokens INTEGER NOT NULL)")
    db.execute("INSERT OR IGNORE INTO spend VALUES (1, 0)")
    db.commit()
    have = {r[0] for r in db.execute("SELECT hash FROM vec")}
    todo, total = [], 0
    with gzip.open(a.src, "rt", encoding="utf-8", newline="") as f:
        for h, t in csv.reader(f):
            total += 1
            if h not in have:
                todo.append((h, t[:MAX_CHARS]))
    if a.limit:
        todo = todo[:a.limit]
    print(f"{total} distinct chunks, {len(have)} cached, {len(todo)} to embed", flush=True)
    batches = [todo[i:i + a.batch] for i in range(0, len(todo), a.batch)]

    lock = threading.Lock()
    st = {"done": 0, "tokens": db.execute("SELECT tokens FROM spend").fetchone()[0], "stop": False, "t0": time.time(), "new": 0, "failed": 0}

    def post(batch):
        """POST one batch; retry transient errors. Returns the parsed response, or None if it keeps failing.
        Raises urllib.error.HTTPError(400) so the caller can split the batch."""
        body = json.dumps({"input": [t if t.strip() else "." for _, t in batch], "dimensions": DIM}).encode()
        req = urllib.request.Request(url, body, {"api-key": key, "Content-Type": "application/json"})
        for attempt in range(40):
            try:
                return json.load(urllib.request.urlopen(req, timeout=180))
            except urllib.error.HTTPError as e:
                if e.code in (429, 500, 502, 503, 504):
                    time.sleep(min(int(e.headers.get("Retry-After", "5")) + attempt, 60))
                    continue
                raise
            except (urllib.error.URLError, TimeoutError):
                time.sleep(min(3 + attempt, 60))
        return None

    def store(batch, res):
        data = sorted(res["data"], key=lambda r: r["index"])
        rows = [(h, struct.pack(f"<{DIM}e", *d["embedding"])) for (h, _), d in zip(batch, data)]
        with lock:
            db.executemany("INSERT OR REPLACE INTO vec VALUES (?,?)", rows)
            st["tokens"] += res["usage"]["total_tokens"]
            db.execute("UPDATE spend SET tokens=?", (st["tokens"],))
            db.commit()
            st["done"] += len(rows)
            usd = st["tokens"] * PRICE_PER_M / 1e6
            if usd > a.max_usd:
                st["stop"] = True
                print(f"STOP: spend ${usd:.2f} exceeded cap ${a.max_usd}", flush=True)
            if (st["done"] // a.batch) % 25 == 0:
                rate = st["done"] / (time.time() - st["t0"])
                print(f"{st['done']}/{len(todo)}  {rate:.0f}/s  tokens {st['tokens']:,}  ${usd:.2f}  "
                      f"eta {(len(todo) - st['done']) / max(rate, 1) / 60:.0f} min", flush=True)

    def fail(batch, why):
        with lock:
            st["failed"] += len(batch)
        print(f"skipped {len(batch)} chunk(s): {why} ({[h[:10] for h, _ in batch][:3]})", flush=True)

    def work(batch):
        if st["stop"]:
            return
        try:
            res = post(batch)
        except urllib.error.HTTPError as e:
            if e.code != 400:
                raise
            detail = e.read()[:200].decode("utf-8", "replace")
            if len(batch) > 1:                              # find the offending chunk by halving the batch
                mid = len(batch) // 2
                work(batch[:mid]); work(batch[mid:])
                return
            h, t = batch[0]                                 # single chunk rejected: shrink it and retry
            for cut in (8000, 4000, 2000):
                try:
                    res = post([(h, t[:cut])])
                    store([(h, t)], res)
                    print(f"chunk {h[:10]} accepted only when cut to {cut} chars", flush=True)
                    return
                except urllib.error.HTTPError as e2:
                    if e2.code != 400:
                        raise
            fail(batch, "400 even at 2000 chars: " + detail.replace(chr(10), " "))
            return
        if res is None:
            fail(batch, "gave up after retries")
            return
        store(batch, res)

    with ThreadPoolExecutor(a.workers) as ex:
        list(ex.map(work, batches))
    n = db.execute("SELECT count(*) FROM vec").fetchone()[0]
    print(f"failed batches: {st['failed']} (rerun to retry them)", flush=True)
    print(f"done: {n}/{total} cached, tokens {st['tokens']:,}, ${st['tokens'] * PRICE_PER_M / 1e6:.2f}", flush=True)


if __name__ == "__main__":
    main()
