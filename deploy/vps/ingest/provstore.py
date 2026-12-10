"""Write provenance rows (plugin_alias, plugin_source, doc_files, chunk_source, excluded_chunks) for one plugin.

Used by ingest.py in two ways with the same code: inside the per-plugin transaction of a normal ingest, and as a
provenance-only pass (backfill, or an inventory-only change) that never touches chunks or embeddings. Idempotent: the plugin's
provenance rows are replaced as a unit, so re-running with the same input leaves identical rows."""
import gzip, hashlib, json, os

import provenance as P


def sha256s(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def read_inventory(inv_dir, pid):
    """Inventory dict + sha of its bytes, or (None, None). Layout: <inv_dir>/<shard>/<pid>.json.gz (see build_inventory.py)."""
    if not inv_dir:
        return None, None
    p = os.path.join(inv_dir, pid[0].lower() if pid[0].isalnum() else "_", pid + ".json.gz")
    if not os.path.exists(p):
        return None, None
    raw = gzip.decompress(open(p, "rb").read())
    inv = json.loads(raw.decode("utf-8"))
    if inv.get("v") != P.INVENTORY_VERSION or inv.get("plugin") != pid:
        raise ValueError(f"{pid}: inventory version/plugin mismatch")
    return inv, hashlib.sha256(raw).hexdigest()


def status_for(inv, chunks):
    """'verified' only when the inventory's kept chunks equal the corpus chunks position by position."""
    if inv is None:
        return "absent"
    kept = [(f["path"], c["n"], c["sha"]) for f in inv["files"] for c in f["chunks"] if c["keep"]]
    pub = [(c["path"], c["n"], sha256s(c["text"].replace("\x00", ""))) for c in chunks]
    return "verified" if kept == pub else "unverified"


def build_rows(pid, chunks, inv, entry, repo_entry=None):
    """Pure function: everything to store for one plugin. `chunks` = corpus chunk list in ord order (ord = index + 1)."""
    inv_files = {f["path"]: f for f in (inv or {}).get("files", [])}
    inv_chunks = {(f["path"], c["n"]): c for f in (inv or {}).get("files", []) for c in f["chunks"]}
    order, counts = [], {}
    for c in chunks:                                   # files that own indexed chunks, in first-seen order
        key = c["path"]
        if key not in counts:
            order.append((key, c["src"]))
            counts[key] = 0
        counts[key] += 1
    files = []                                         # inventory files first (complete list), then any unseen chunk files
    for f in (inv or {}).get("files", []):
        files.append((f["path"], f["source"], f))
    for path, src in order:
        if path not in inv_files:
            files.append((path, src, None))
    rows_files = []
    for path, src, f in files:
        kept = counts.get(path, 0)
        total = f["chunks_total"] if f else None
        ex = dict(f["excluded"]) if f else {}
        status = ("indexed" if kept and kept == total else "partial" if kept else "excluded") if f else "unknown"
        rows_files.append(dict(path=path, source=src, file_ord=(f["file_ord"] if f else 10_000 + len(rows_files)),
                               doc_class=(f["doc_class"] if f else P.doc_class(path, src)), title=(f or {}).get("title"),
                               chars=(f or {}).get("chars"), lines=(f or {}).get("lines"), raw_sha256=(f or {}).get("raw_sha256"),
                               truncated=bool((f or {}).get("truncated")), chunks_total=total, chunks_indexed=kept,
                               embed_status=status, excluded=ex))
    rows_chunks = []
    for i, c in enumerate(chunks):
        ic = inv_chunks.get((c["path"], c["n"]))
        use = ic if ic and ic["sha"] == sha256s(c["text"].replace("\x00", "")) else None   # lines only from a matching chunk
        rows_chunks.append(dict(ord=i + 1, path=c["path"], n=c["n"], heading=[h.replace("\x00", "") for h in c["heading"]],
                                heading_line=use["hl"] if use else None, line_start=use["ls"] if use and use["lv"] else None,
                                line_end=use["le"] if use and use["lv"] else None, lines_verified=bool(use and use["lv"])))
    rows_excl = []
    for f in (inv or {}).get("files", []):
        for c in f["chunks"]:
            if not c["keep"]:
                rows_excl.append(dict(path=f["path"], n=c["n"], heading=c["heading"], kind=c["kind"], reason=c["reason"],
                                      chars=c["chars"], sha=c["sha"]))
    src = (inv or {}).get("source", {})
    repo_entry = repo_entry or {}
    plug = dict(repo=src.get("repo") or entry.get("repo"), docs_dir=src.get("docs_dir"), has_docs=bool(src.get("has_docs")),
                has_wiki=bool(src.get("has_wiki")), docs_commit=src.get("docs_commit"), wiki_commit=src.get("wiki_commit"),
                pushed_at=src.get("pushed_at"), retrieved_at=src.get("retrieved_at"), retrieved_basis=src.get("retrieved_basis"),
                at_file_cap=bool(src.get("at_file_cap")), limits=src.get("limits"))
    aliases = P.aliases(entry or {}, pid)
    return plug, aliases, rows_files, rows_chunks, rows_excl


def write(cur, pid, chunks, inv, inv_sha, entry):
    plug, aliases, rows_files, rows_chunks, rows_excl = build_rows(pid, chunks, inv, entry or {})
    status = status_for(inv, chunks)
    cur.execute("DELETE FROM doc_files WHERE plugin_id = %s", (pid,))           # cascades chunk_source + excluded_chunks
    cur.execute("DELETE FROM plugin_alias WHERE plugin_id = %s", (pid,))
    cur.execute("""INSERT INTO plugin_source (plugin_id, repo, docs_dir, has_docs, has_wiki, docs_commit, wiki_commit, pushed_at,
                       retrieved_at, retrieved_basis, at_file_cap, limits, inventory_status, inventory_sha, updated_at)
                   VALUES (%(pid)s, %(repo)s, %(docs_dir)s, %(has_docs)s, %(has_wiki)s, %(docs_commit)s, %(wiki_commit)s,
                       %(pushed_at)s, %(retrieved_at)s, %(retrieved_basis)s, %(at_file_cap)s, %(limits)s, %(st)s, %(sha)s, now())
                   ON CONFLICT (plugin_id) DO UPDATE SET repo=EXCLUDED.repo, docs_dir=EXCLUDED.docs_dir, has_docs=EXCLUDED.has_docs,
                       has_wiki=EXCLUDED.has_wiki, docs_commit=EXCLUDED.docs_commit, wiki_commit=EXCLUDED.wiki_commit,
                       pushed_at=EXCLUDED.pushed_at, retrieved_at=EXCLUDED.retrieved_at, retrieved_basis=EXCLUDED.retrieved_basis,
                       at_file_cap=EXCLUDED.at_file_cap, limits=EXCLUDED.limits, inventory_status=EXCLUDED.inventory_status,
                       inventory_sha=EXCLUDED.inventory_sha, updated_at=now()""",
                {**plug, "pid": pid, "limits": json.dumps(plug["limits"]) if plug["limits"] else None, "st": status, "sha": inv_sha})
    with cur.copy("COPY plugin_alias (plugin_id, kind, alias, alias_norm) FROM STDIN") as cp:
        for kind, alias in aliases:
            cp.write_row((pid, kind, alias, P.norm_alias(alias)))
    with cur.copy("""COPY doc_files (plugin_id, path, source, file_ord, doc_class, title, chars, lines, raw_sha256, truncated,
                         chunks_total, chunks_indexed, embed_status, excluded) FROM STDIN""") as cp:
        for f in rows_files:
            cp.write_row((pid, f["path"], f["source"], f["file_ord"], f["doc_class"], f["title"], f["chars"], f["lines"],
                          f["raw_sha256"], f["truncated"], f["chunks_total"], f["chunks_indexed"], f["embed_status"],
                          json.dumps(f["excluded"])))
    fid = {p: i for p, i in cur.execute("SELECT path, file_id FROM doc_files WHERE plugin_id = %s", (pid,)).fetchall()}
    with cur.copy("""COPY chunk_source (plugin_id, ord, file_id, n, heading_path, heading_line, line_start, line_end, lines_verified)
                     FROM STDIN""") as cp:
        for c in rows_chunks:
            cp.write_row((pid, c["ord"], fid[c["path"]], c["n"], c["heading"], c["heading_line"], c["line_start"], c["line_end"],
                          c["lines_verified"]))
    with cur.copy("COPY excluded_chunks (file_id, n, heading_path, kind, reason, chars, text_sha256) FROM STDIN") as cp:
        for c in rows_excl:
            cp.write_row((fid[c["path"]], c["n"], c["heading"], c["kind"], c["reason"], c["chars"], c["sha"]))
    return {"files": len(rows_files), "chunks": len(rows_chunks), "excluded": len(rows_excl), "status": status}
