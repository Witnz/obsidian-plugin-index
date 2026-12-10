"""Dry-run of the provenance backfill (read-only, no DB writes).
Aligns every DB chunk (dumped from the database host) with the `corpus` branch checkout the DB was ingested from, by position
(ord = index+1, exactly how ingest.py assigned it) and verifies sha256(text) and heading. Reports unmatched/ambiguous.
usage: provenance_dryrun.py <db_chunks.tsv> <corpus_checkout_dir> <out.json>"""
import collections, gzip, hashlib, json, os, re, sys

tsv, corpus, out = sys.argv[1:4]
H = lambda s: hashlib.sha256(s.encode("utf-8")).hexdigest()
clean = lambda s: s.replace("\x00", "") if isinstance(s, str) else s


def unesc(s):          # COPY text format escapes
    return re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t", "r": "\r", "\\": "\\"}.get(m.group(1), m.group(1)), s)


def parse_arr(s):      # Postgres array literal ({a,"b c"}) -> list; the heading column holds the literal of the heading path
    s = s.strip()
    if not s or s == "{}":
        return []
    out, i, n = [], 1, len(s) - 1
    while i < n:
        if s[i] == '"':
            i += 1; buf = []
            while s[i] != '"':
                if s[i] == "\\": i += 1
                buf.append(s[i]); i += 1
            out.append("".join(buf)); i += 1
        else:
            j = i
            while j < n and s[j] != ",": j += 1
            out.append(s[i:j]); i = j
        if i < n and s[i] == ",": i += 1
    return out


db = collections.defaultdict(list)
for ln in open(tsv, encoding="utf-8"):
    p = ln.rstrip("\n").split("\t")
    if len(p) >= 5:
        db[p[0]].append((int(p[1]), p[2], p[3], unesc(p[4])))

idx = json.load(open(os.path.join(corpus, "index.json"), encoding="utf-8"))
res = collections.Counter()
bad = collections.defaultdict(list)
dup_hash_plugins = 0; dup_hash_chunks = 0
files_total = 0; files_nc = 0; src_ct = collections.Counter(); kinds = collections.Counter()
for pid in sorted(set(db) | set(idx["plugins"])):
    rows = db.get(pid, [])
    drows = [r for r in rows if r[1] == "chunk"]
    path = os.path.join(corpus, "plugins", pid[0].lower() if pid[0].isalnum() else "_", pid + ".jsonl.gz")
    if not os.path.exists(path):
        res["plugin_no_corpus_file"] += 1
        if drows: bad["db_chunks_without_corpus_file"].append(pid)
        res["card_only_plugins"] += not drows and bool(rows)
        continue
    lines = [json.loads(l) for l in gzip.decompress(open(path, "rb").read()).decode("utf-8").split("\n") if l]
    meta, chunks = lines[0], lines[1:]
    if not rows:
        res["corpus_plugin_not_in_db"] += 1; bad["corpus_plugin_not_in_db"].append(pid); continue
    res["plugins_compared"] += 1
    ok = True
    if len(chunks) != len(drows):
        ok = False; bad["count_mismatch"].append((pid, len(chunks), len(drows)))
    hs = collections.Counter(H(clean(c["text"])) for c in chunks)
    d = sum(v - 1 for v in hs.values() if v > 1)
    dup_hash_chunks += d; dup_hash_plugins += d > 0
    for i, c in enumerate(chunks):
        res["chunks_corpus"] += 1
        if i >= len(drows):
            continue
        o, k, h, hd = drows[i]
        if o != i + 1:
            ok = False; res["ord_mismatch"] += 1; bad["ord_mismatch"].append((pid, i + 1, o)); continue
        if h != H(clean(c["text"])):
            ok = False; res["hash_mismatch"] += 1; bad["hash_mismatch"].append((pid, o)); continue
        if parse_arr(hd) != [clean(x) for x in c["heading"]]:
            res["heading_mismatch"] += 1; bad["heading_mismatch"].append((pid, o))
        res["chunks_aligned"] += 1
        for key in ("src", "path", "n"):
            if c.get(key) in (None, ""): res["missing_" + key] += 1
        src_ct[c["src"]] += 1; kinds[c["kind"]] += 1
    # file structure
    byf = collections.OrderedDict()
    for c in chunks:
        byf.setdefault((c["src"], c["path"]), []).append(c["n"])
    files_total += len(byf)
    for k, ns in byf.items():
        if ns != list(range(ns[0], ns[0] + len(ns))):
            files_nc += 1          # kept-chunk numbers have gaps (dropped chunks in between) - expected, informational
    res["plugins_fully_aligned"] += ok
res.update({"files_with_kept_chunks": files_total, "files_with_gaps_in_n": files_nc,
            "plugins_with_duplicate_text": dup_hash_plugins, "duplicate_text_chunks": dup_hash_chunks})
summary = {"db_plugins": len(db), "db_chunk_rows": sum(len(v) for v in db.values()),
           "corpus_plugins_in_index": len(idx["plugins"]), "counters": dict(res), "sources": dict(src_ct), "kinds": dict(kinds),
           "problem_counts": {k: len(v) for k, v in bad.items()}, "problem_samples": {k: v[:10] for k, v in bad.items()}}
json.dump(summary, open(out, "w", encoding="utf-8"), indent=1, ensure_ascii=False)
print(json.dumps(summary, indent=1, ensure_ascii=False)[:4000])
