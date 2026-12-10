"""Build the source-file inventory (one JSON per plugin) from hygiene output + the raw files.

The inventory preserves *source structure* for every fetched documentation file, including files and chunks that hygiene
excluded from the embedding index (reason recorded, text NOT included: the public corpus branch stays text-for-kept-chunks
only). Chunk text is never needed here; ingest joins kept chunks to inventory chunks by (path, n).

  build_inventory.py --root <repo>/plugins --chunks <dir with chunks.jsonl> --out <dir> [--corpus <checkout of the corpus branch>]
                     [--repos data/repos.json --state data/state.json] [--only id,id]
Per plugin it writes <out>/<shard>/<id>.json.gz and, with --corpus, marks the inventory `verified` only when its kept chunks equal
the published corpus chunks position by position (same path, n and sha256(text)); otherwise `unverified` (sources changed since)."""
import argparse, collections, gzip, hashlib, json, os, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, ".."))
import provenance as P
import dataset as D
import hygiene as H


def sha256s(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def iter_plugin_records(chunks_path):
    """Group the (plugin-sorted) chunks.jsonl into (plugin_id, [records]) without loading the file."""
    cur, buf = None, []
    with open(chunks_path, encoding="utf-8") as f:
        for ln in f:
            r = json.loads(ln)
            if r["plugin"] != cur:
                if buf:
                    yield cur, buf
                cur, buf = r["plugin"], []
            buf.append(r)
    if buf:
        yield cur, buf


def file_map(root, pid):
    """rel path -> absolute path for the plugin's fetched documentation files (same rel formula as hygiene)."""
    out = {}
    for _pid, src, path, fname in H.corpus_files(root, only={H._safe(pid)}):
        if _pid != H._safe(pid):
            continue
        shard = os.path.relpath(path, root).split(os.sep)[0]
        rel = os.path.relpath(path, os.path.join(root, shard, H._safe(pid))).replace("\\", "/")
        out[rel] = (src, path)
    return out


def build(pid, recs, root, repo=None, fetched=None):
    files = collections.OrderedDict()
    for r in recs:
        files.setdefault((r["source"], r["path"]), []).append(r)
    fm = file_map(root, pid)
    inv_files, mtimes = [], []
    for ford, ((src, rel), rs) in enumerate(files.items()):
        ap = fm.get(rel, (src, None))[1]
        raw = text = ""
        size = 0
        if ap and os.path.exists(ap):
            with open(ap, "rb") as fh:
                b = fh.read()
            size = len(b)
            raw = b.decode("utf-8", errors="ignore")
            text = raw[:P.LIMITS["read_chars"]]
            mtimes.append(os.path.getmtime(ap))
        loc = P.locate_lines(text, rs) if text else [dict(heading_line=None, line_start=None, line_end=None, lines_verified=False)] * len(rs)
        chunks, excl = [], collections.Counter()
        for r, l in zip(rs, loc):
            if not r["keep"]:
                excl[r["drop"]] += 1
            chunks.append({"n": r["n"], "heading": r["heading"], "kind": r["kind"], "keep": r["keep"], "reason": r["drop"],
                           "chars": len(r["text"]), "sha": sha256s(r["text"]), "hl": l["heading_line"],
                           "ls": l["line_start"], "le": l["line_end"], "lv": l["lines_verified"]})
        kept = sum(1 for c in chunks if c["keep"])
        title = next((c["heading"][0] for c in chunks if c["heading"]), "")
        inv_files.append({"path": rel, "source": src, "file_ord": ford, "doc_class": P.doc_class(rel, src), "title": title,
                          "chars": len(raw), "bytes": size, "lines": len(raw.splitlines()) if raw else None,
                          "raw_sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest() if raw else None,
                          "truncated": len(raw) > P.LIMITS["read_chars"], "chunks_total": len(chunks), "chunks_indexed": kept,
                          "embed_status": "indexed" if kept == len(chunks) and kept else "excluded" if not kept else "partial",
                          "excluded": dict(excl), "chunks": chunks})
    per_source = collections.Counter(f["source"] for f in inv_files)
    repo = repo or {}
    fetched = fetched or {}
    return {"v": P.INVENTORY_VERSION, "plugin": pid,
            "source": {"repo": repo.get("canonical") or repo.get("repo"), "readme_name": repo.get("readmeName"),
                       "docs_dir": repo.get("docsDir"), "has_docs": bool(repo.get("hasDocs")), "has_wiki": bool(repo.get("hasWiki") or repo.get("hasWikiEnabled")),
                       "docs_commit": fetched.get("docs_commit"), "wiki_commit": fetched.get("wiki"),
                       "pushed_at": repo.get("contentPushedAt") or repo.get("pushedAt"),
                       "retrieved_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(max(mtimes))) if mtimes else None,
                       "retrieved_basis": "file_mtime" if mtimes else None,
                       "files_by_source": dict(per_source),
                       "at_file_cap": any(n >= P.LIMITS["max_files_per_source"] for n in per_source.values()),
                       "limits": P.LIMITS},
            "files": inv_files}


def verify_against_corpus(inv, corpus_chunks):
    """'verified' iff the kept inventory chunks equal the published chunks one-to-one in order (path, n, sha256(text))."""
    kept = [(f["path"], c["n"], c["sha"]) for f in inv["files"] for c in f["chunks"] if c["keep"]]
    pub = [(c["path"], c["n"], hashlib.sha256(c["text"].replace("\x00", "").encode("utf-8")).hexdigest()) for c in corpus_chunks]
    if kept == pub:
        return "verified", 0
    return "unverified", len(set(kept) ^ set(pub))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--chunks", required=True, help="directory containing chunks.jsonl (hygiene --emit output)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--corpus", help="checkout of the corpus branch, for verification")
    ap.add_argument("--repos", default=os.path.join(HERE, "..", "..", "data", "repos.json"))
    ap.add_argument("--state", default=os.path.join(HERE, "..", "..", "data", "state.json"))
    ap.add_argument("--only")
    ap.add_argument("--exclude", default=os.path.join(HERE, "..", "..", "exclude.json"),
                    help="takedown list: these plugins (and repositories that no longer exist) get no inventory")
    a = ap.parse_args()
    repos = {e["id"]: e for e in D.load_json(a.repos, [])}
    takedown = {(p if isinstance(p, str) else p.get("id")) for p in ((D.load_json(a.exclude, {}) or {}).get("plugins") or [])}
    takedown |= {i for i, e in repos.items() if e.get("exists") is False}
    state = (D.load_json(a.state, {}) or {}).get("fetched", {})
    only = set(a.only.split(",")) if a.only else None
    stats = collections.Counter()
    os.makedirs(a.out, exist_ok=True)
    index = {}
    for pid, recs in iter_plugin_records(os.path.join(a.chunks, "chunks.jsonl")):
        if (only and pid not in only) or pid in takedown:
            stats["skipped_takedown" if pid in takedown else "skipped_only"] += 1
            continue
        inv = build(pid, recs, a.root, repos.get(pid), state.get(pid))
        status, diff = "unverified", None
        if a.corpus:
            cp = os.path.join(a.corpus, *D.plugin_path(pid).split("/"))
            if os.path.exists(cp):
                _m, cch = D.parse_plugin(D.read_plugin_bytes(cp))
                status, diff = verify_against_corpus(inv, cch)
            else:
                status = "verified" if not any(c["keep"] for f in inv["files"] for c in f["chunks"]) else "unverified"
        inv["status"] = status
        raw = (json.dumps(inv, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        d = os.path.join(a.out, pid[0].lower() if pid[0].isalnum() else "_")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, pid + ".json.gz"), "wb") as f:
            f.write(D.gz(raw))
        index[pid] = {"sha": D.sha256(raw), "status": status, "files": len(inv["files"]), "diff": diff}
        stats["plugins"] += 1
        stats[status] += 1
        stats["files"] += len(inv["files"])
        stats["files_excluded"] += sum(1 for f in inv["files"] if f["embed_status"] == "excluded")
        stats["files_partial"] += sum(1 for f in inv["files"] if f["embed_status"] == "partial")
        stats["chunks"] += sum(len(f["chunks"]) for f in inv["files"])
        stats["lines_verified"] += sum(1 for f in inv["files"] for c in f["chunks"] if c["keep"] and c["lv"])
        stats["kept_chunks"] += sum(1 for f in inv["files"] for c in f["chunks"] if c["keep"])
        stats["truncated_files"] += sum(1 for f in inv["files"] if f["truncated"])
        stats["at_file_cap"] += inv["source"]["at_file_cap"]
    with open(os.path.join(a.out, "inventory-index.json"), "w", encoding="utf-8") as f:
        json.dump({"v": P.INVENTORY_VERSION, "plugins": index}, f, separators=(",", ":"))
    print(json.dumps(dict(stats), indent=1))


if __name__ == "__main__":
    main()
