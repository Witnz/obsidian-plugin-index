"""Plugin documentation retrieval (read-only). Separate from discovery search: nothing here touches embeddings or ranking.

Every answer states what kind of answer it is:
  indexed_complete        the selection rule was closed and fully returned (all pages consumed) - complete for INDEXED material
  partial                 ranked/top-k material: never complete
  incomplete_source_coverage / excluded_in_hygiene / not_documented / implementation_unverifiable   (see `verdicts`)
Functions take an open psycopg connection and return JSON-serialisable dicts. CLI: `docapi.py batch` reads JSON requests (one per
line) on stdin and prints one JSON response per line; connection settings come from the environment (PGHOST, PGDATABASE, PGUSER, POSTGRES_PASSWORD)."""
import json, os, re, sys

PAGE = 200                     # default chunks per page; the caller can ask for fewer, never more than MAX_PAGE
MAX_PAGE = 500
SETTINGS_HEAD_RX = r"(setting|option|configur|preference)"
SETTINGS_PATH_RX = r"(setting|config|option|preference)"
LANG_REASONS = {"non-latin", "non-english"}
STOP = set("a an the and or of to in on for with my i me is it that this be as at by from how can do you your want need like when "
           "what are all every list show give tell me about does did has have which who where why".split())
ENUM_Q = re.compile(r"\b(all|every|complete|full|entire|exhaustive|list|enumerate)\b.*\b(option|setting|configur|preference|parameter|"
                    r"property|properties|command|hotkey|field|variable)s?\b|\bwhat are (all|the)\b.*\b(option|setting|configur|preference)", re.I)
IMPL_Q = re.compile(r"\b(source code|implementation|internally|under the hood|hidden|undocumented|default value in code|"
                    r"how is it implemented|class|function|algorithm|api internals?)\b", re.I)


GENERIC = set("setting settings option options configuration configurations configure configuring preference preferences page pages "
              "section sections list show give tell describe documented documentation plugin feature features work works use used using "
              "available possible default defaults".split()) | STOP


def stem(w):
    return w[:-3] + "y" if w.endswith("ies") and len(w) > 4 else w[:-1] if w.endswith("s") and not w.endswith("ss") and len(w) > 3 else w


def norm(s):
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def toks(s):
    return [w for w in re.findall(r"[a-z0-9]+", (s or "").lower()) if w not in STOP and len(w) > 1]


# ---- 1. identity ---------------------------------------------------------------------------------------------------
TIERS = ["id", "name", "repo", "repo_name"]


def resolve_plugin(conn, q):
    """Exact, tiered resolution. Never guesses: several plugins at the best tier -> 'ambiguous' with every candidate."""
    n = norm(q)
    if not n:
        return {"status": "not_found", "query": q, "candidates": []}
    rows = conn.execute("""SELECT a.plugin_id, a.kind, a.alias, p.repo, p.delisted,
                                  (SELECT alias FROM plugin_alias n WHERE n.plugin_id = a.plugin_id AND n.kind = 'name' LIMIT 1)
                           FROM plugin_alias a JOIN plugins p ON p.id = a.plugin_id WHERE a.alias_norm = %s""", (n,)).fetchall()
    best = {}
    for pid, kind, alias, repo, delisted, name in rows:
        t = TIERS.index(kind)
        if pid not in best or t < best[pid][0]:
            best[pid] = (t, kind, alias, repo, delisted, name)
    if not best:
        near = conn.execute("""SELECT DISTINCT plugin_id, alias FROM plugin_alias WHERE kind IN ('id', 'name') AND alias_norm LIKE %s
                               ORDER BY 1 LIMIT 10""", (n + "%",)).fetchall()
        return {"status": "not_found", "query": q, "candidates": [], "near": [{"id": p, "alias": a} for p, a in near]}
    top = min(v[0] for v in best.values())
    cands = [{"id": pid, "matched_on": v[1], "alias": v[2], "name": v[5], "repo": v[3], "delisted": v[4]}
             for pid, v in sorted(best.items()) if v[0] == top]
    others = [{"id": pid, "matched_on": v[1], "alias": v[2]} for pid, v in sorted(best.items()) if v[0] != top]
    return {"status": "unique" if len(cands) == 1 else "ambiguous", "query": q, "candidates": cands, "lower_tier_matches": others}


# ---- 2. inventory --------------------------------------------------------------------------------------------------
def plugin_status(conn, pid):
    r = conn.execute("""SELECT s.repo, s.docs_dir, s.has_docs, s.has_wiki, s.docs_commit, s.wiki_commit, s.pushed_at, s.retrieved_at,
                               s.retrieved_basis, s.at_file_cap, s.inventory_status,
                               (SELECT count(*) FROM chunks c WHERE c.plugin_id = %(p)s AND c.kind = 'chunk'),
                               (SELECT count(*) FROM chunk_source x WHERE x.plugin_id = %(p)s)
                        FROM plugins p LEFT JOIN plugin_source s ON s.plugin_id = p.id WHERE p.id = %(p)s""", {"p": pid}).fetchone()
    if not r:
        return None
    keys = ["repo", "docs_dir", "has_docs", "has_wiki", "docs_commit", "wiki_commit", "pushed_at", "retrieved_at", "retrieved_basis",
            "at_file_cap", "inventory_status", "chunks", "chunks_with_source"]
    d = dict(zip(keys, r))
    for k in ("pushed_at", "retrieved_at"):
        d[k] = d[k].isoformat() if d[k] else None
    d["provenance_complete"] = d["chunks"] == d["chunks_with_source"]
    return d


def list_files(conn, pid, doc_class=None):
    rows = conn.execute("""SELECT path, source, file_ord, doc_class, title, chars, lines, truncated, chunks_total, chunks_indexed,
                                  embed_status, excluded
                           FROM doc_files WHERE plugin_id = %s AND (%s::text IS NULL OR doc_class = %s) ORDER BY file_ord, path""",
                        (pid, doc_class, doc_class)).fetchall()
    keys = ["path", "source", "file_ord", "doc_class", "title", "chars", "lines", "truncated", "chunks_total", "chunks_indexed",
            "embed_status", "excluded"]
    return {"plugin": pid, "source_status": plugin_status(conn, pid), "files": [dict(zip(keys, r)) for r in rows]}


# ---- citations -----------------------------------------------------------------------------------------------------
def cite(st, row):
    """Exact reference. Line numbers only when verified; commit only when recorded (otherwise retrieved_at is the pin)."""
    path = row["path"]
    ref = {"plugin": row["plugin_id"], "repo": st.get("repo"), "path": path, "source": row["source"], "chunk": row["n"],
           "heading_path": row["heading_path"], "heading_line": row["heading_line"],
           "lines": [row["line_start"], row["line_end"]] if row["lines_verified"] else None,
           "commit": st.get("wiki_commit") if row["source"] == "wiki" else st.get("docs_commit") if row["source"] == "docs" else None,
           "retrieved_at": st.get("retrieved_at")}
    return ref


def _chunk_row(r):
    keys = ["plugin_id", "ord", "path", "source", "doc_class", "file_ord", "n", "heading_path", "heading_line", "line_start",
            "line_end", "lines_verified", "text"]
    return dict(zip(keys, r))


CHUNK_SQL = """SELECT plugin_id, ord, path, source, doc_class, file_ord, n, heading_path, heading_line, line_start, line_end,
                      lines_verified, text FROM doc_chunks"""


def _page(conn, st, where, params, cursor, limit):
    """Keyset pagination over (file_ord, n): the cursor is the last (file_ord, n) returned, so pages are stable and gap-free."""
    limit = max(1, min(int(limit or PAGE), MAX_PAGE))
    cur_ord, cur_n = (cursor or [-1, -1])
    rows = conn.execute(f"{CHUNK_SQL} WHERE {where} AND (file_ord, n) > (%s, %s) ORDER BY file_ord, n LIMIT %s",
                        (*params, cur_ord, cur_n, limit + 1)).fetchall()
    more = len(rows) > limit
    rows = [_chunk_row(r) for r in rows[:limit]]
    items = [{"ord": r["ord"], "text": r["text"], "citation": cite(st, r), "doc_class": r["doc_class"]} for r in rows]
    nxt = None
    if more and rows:
        last = rows[-1]
        nxt = [last["file_ord"], last["n"]]
    return items, nxt


# ---- 3. sections and files -----------------------------------------------------------------------------------------
def get_section(conn, pid, path, heading_prefix=None, cursor=None, limit=None):
    """All indexed chunks of one file (optionally one heading subtree), in document order, with paging."""
    st = plugin_status(conn, pid)
    where, params = "plugin_id = %s AND path = %s", [pid, path]
    if heading_prefix:
        where += " AND heading_path[1:%s] = %s::text[]"
        params += [len(heading_prefix), heading_prefix]
    items, nxt = _page(conn, st, where, params, cursor, limit)
    f = conn.execute("SELECT chunks_total, chunks_indexed, embed_status, excluded, truncated FROM doc_files WHERE plugin_id = %s AND path = %s",
                     (pid, path)).fetchone()
    resp = {"plugin": pid, "path": path, "heading_prefix": heading_prefix, "items": items, "next_cursor": nxt,
            "file": dict(zip(["chunks_total", "chunks_indexed", "embed_status", "excluded", "truncated"], f)) if f else None}
    resp["completeness"] = _verdicts(conn, st, pid, selection=("file", path), complete_selection=nxt is None,
                                     paged=cursor is not None, files=[path] if f else [], returned=len(items), question=None)
    return resp


# ---- 4. enumeration with a closed selection rule ---------------------------------------------------------------------
def enumerate_scope(conn, pid, scope="settings", cursor=None, limit=None, question=None):
    """Closed rules (deterministic, independent of ranking):
      settings  every indexed chunk whose heading path matches setting/option/configur/preference, plus every chunk of files whose
                path matches the same words (README headings or docs/settings/*.md pages)
      all       every indexed chunk of the plugin
      file:<p>  every indexed chunk of file <p>;  files:<p1>\n<p2>  the same for several files
    Paging walks (file_ord, n); the answer is complete only when the last page has been read."""
    st = plugin_status(conn, pid)
    if scope == "settings":
        where, params = "plugin_id = %s AND (path ~* %s OR EXISTS (SELECT 1 FROM unnest(heading_path) h WHERE h ~* %s))", [pid, SETTINGS_PATH_RX, SETTINGS_HEAD_RX]
    elif scope == "all":
        where, params = "plugin_id = %s", [pid]
    elif scope.startswith("file:"):
        where, params = "plugin_id = %s AND path = %s", [pid, scope[5:]]
    elif scope.startswith("files:"):
        where, params = "plugin_id = %s AND path = ANY(%s)", [pid, scope[6:].split("\n")]
    else:
        raise ValueError(f"unknown scope {scope!r}")
    items, nxt = _page(conn, st, where, params, cursor, limit)
    total = conn.execute(f"SELECT count(*), count(DISTINCT path) FROM doc_chunks WHERE {where}", params).fetchone()
    files = [r[0] for r in conn.execute(f"SELECT DISTINCT path FROM doc_chunks WHERE {where}", params).fetchall()]
    resp = {"plugin": pid, "scope": scope, "total_chunks": total[0], "total_files": total[1], "items": items, "next_cursor": nxt}
    resp["completeness"] = _verdicts(conn, st, pid, selection=(scope,), complete_selection=nxt is None, paged=cursor is not None,
                                     files=files, returned=len(items), question=question, total=total[0])
    return resp


def claim_for(selection0):
    if selection0 == "settings":
        return ("complete for the selection rule over indexed documentation: every indexed chunk whose heading path or file path names "
                "settings/options/configuration/preferences; options described under other headings, and anything not documented, are not included")
    return "complete for the selected file/scope over indexed documentation"


# ---- 5. verdicts -----------------------------------------------------------------------------------------------------------
def _verdicts(conn, st, pid, selection, complete_selection, paged, files, returned, question, total=None):
    """complete_selection: this response ends the selection (no next page). On a later page (paged) that is only 'exhausted';
    the answer is complete only if the caller read every page, which retrieve_all() does and reports as indexed_complete."""
    if st is None:
        return {"verdicts": ["not_documented"], "indexed_complete": False, "reasons": ["plugin unknown"]}
    v, reasons = [], []
    fileset = set(files)
    excl_files = conn.execute("""SELECT path, doc_class, embed_status, excluded FROM doc_files
                                 WHERE plugin_id = %s AND embed_status IN ('excluded', 'partial') ORDER BY file_ord, path""", (pid,)).fetchall()
    in_scope = [{"path": p, "doc_class": c, "embed_status": s, "excluded": e} for p, c, s, e in excl_files if p in fileset]
    user_excluded = [{"path": p, "embed_status": s, "excluded": e} for p, c, s, e in excl_files
                     if c == "user" and s == "excluded" and p not in fileset]
    src = []
    if st["inventory_status"] == "absent":
        src.append("no source inventory for this plugin: excluded or missing files cannot be listed")
    elif st["inventory_status"] == "unverified":
        src.append("source inventory is out of date relative to the indexed chunks: file lists may be stale")
    if not st["provenance_complete"]:
        src.append("chunk-to-file provenance is incomplete for this plugin")
    if st["at_file_cap"]:
        src.append("the downloader's per-source file cap was reached: some documentation files were never fetched")
    if fileset and conn.execute("SELECT EXISTS (SELECT 1 FROM doc_files WHERE plugin_id = %s AND path = ANY(%s) AND truncated)",
                                (pid, list(fileset))).fetchone()[0]:
        src.append("a file in the selection exceeds the 400,000-character read limit: its tail was never chunked")
    notes = []
    if not st["has_docs"] and not st["has_wiki"]:
        notes.append("only the repository README is indexed (no docs folder or wiki fetched); documentation hosted elsewhere is out of scope")
    elif st["docs_dir"]:
        notes.append(f"indexed sources: README, '{st['docs_dir']}/' folder" + (", wiki" if st["has_wiki"] else "")
                     + "; other folders and external sites are out of scope")
    sources_note = notes[0] if notes else None
    has_items = bool(returned) or bool(total)
    indexed_complete = None if paged else bool(complete_selection and has_items)
    if not has_items and not paged:
        v.append("not_documented")
        reasons.append("no indexed documentation matches the selection rule")
    def other_reasons(e):
        return any(set(x["excluded"]) - LANG_REASONS for x in e)
    wide = user_excluded if (selection and selection[0] in ("settings", "all")) else []
    if other_reasons(in_scope) or other_reasons(wide):
        v.append("excluded_in_hygiene")
    elif in_scope or wide:
        notes.append("some files were excluded only because they are in another language")
    if src:
        v.append("incomplete_source_coverage")
    if indexed_complete and not src:
        v.append("indexed_complete")
    elif indexed_complete is False and has_items:
        v.append("partial")
    if question and IMPL_Q.search(question):
        v.append("implementation_unverifiable")
        reasons.append("the question concerns implementation details; the index contains documentation only, not source code")
    tot = conn.execute("SELECT count(*), count(DISTINCT file_id) FROM chunk_source WHERE plugin_id = %s", (pid,)).fetchone()
    return {"verdicts": v, "indexed_complete": indexed_complete, "final_page": bool(complete_selection),
            "plugin_index": {"chunks": tot[0], "files": tot[1], "sources_indexed": sources_note},
            "source_coverage_issues": src, "scope_notes": notes, "excluded_in_scope": in_scope,
            "user_docs_excluded_elsewhere": user_excluded[:50], "reasons": reasons,
            "claim": claim_for(selection[0] if selection else None) if indexed_complete else "partial or paged"}


def retrieve_all(conn, pid, scope="settings", question=None, cap=5000):
    """Read every page of a closed-rule selection server-side. indexed_complete is True only when the selection was exhausted
    within `cap` chunks; a selection larger than the cap comes back truncated and flagged partial."""
    items, cursor, first, resp = [], None, None, None
    while True:
        resp = enumerate_scope(conn, pid, scope, cursor, MAX_PAGE, question)
        first = first or resp
        items += resp["items"]
        cursor = resp["next_cursor"]
        if cursor is None or len(items) >= cap:
            break
    exhausted = cursor is None
    comp = dict(first["completeness"])
    comp["indexed_complete"] = bool(exhausted and items)
    comp["final_page"] = exhausted
    v = [x for x in comp["verdicts"] if x not in ("partial", "indexed_complete")]
    if comp["indexed_complete"] and not comp["source_coverage_issues"]:
        v.append("indexed_complete")
    elif not exhausted:
        v.append("partial")
    comp["verdicts"] = v
    comp["claim"] = claim_for("settings" if scope == "settings" else scope) if comp["indexed_complete"] else "partial or paged"
    return {"plugin": pid, "scope": scope, "total_chunks": first["total_chunks"], "returned": len(items), "items": items,
            "next_cursor": cursor, "completeness": comp}


# ---- 6. natural-language entry -----------------------------------------------------------------------------------------------
def plugin_tokens(conn, pid):
    out = set()
    for (a,) in conn.execute("SELECT alias FROM plugin_alias WHERE plugin_id = %s AND kind IN ('id', 'name')", (pid,)).fetchall():
        out |= {stem(t) for t in toks(a)}
    return out


def distinctive_terms(conn, pid, question):
    own = plugin_tokens(conn, pid)
    return [t for t in dict.fromkeys(toks(question)) if t not in GENERIC and stem(t) not in own]


def resolve_scope(conn, pid, question):
    """Does the question name a page or section of this plugin's docs ('the Appearance settings page')? Scored by overlap between the
    question's distinctive terms and file titles/paths. Ties are reported, never guessed: more than 3 tied files means no scope."""
    dt = {stem(t) for t in distinctive_terms(conn, pid, question)}
    if not dt:
        return None
    best, top = [], 0
    for path, title in conn.execute("SELECT path, coalesce(title, '') FROM doc_files WHERE plugin_id = %s AND chunks_indexed > 0", (pid,)).fetchall():
        ft = {stem(t) for t in toks(re.sub(r"[-_/.]+", " ", path) + " " + title)}
        sc = len(dt & ft)
        if sc > top:
            best, top = [path], sc
        elif sc == top and sc:
            best.append(path)
    need = 2 if len(dt) >= 2 else 1
    if top >= need and len(best) <= 3:
        return {"status": "resolved", "score": top, "terms": sorted(dt), "files": best}
    if top >= need:
        return {"status": "ambiguous", "score": top, "terms": sorted(dt), "candidates": best[:10]}
    return {"status": "none", "terms": sorted(dt)}


def unseen_terms(conn, pid, question):
    out = []
    for t in dict.fromkeys(toks(question)):
        hit = conn.execute("SELECT EXISTS (SELECT 1 FROM chunks WHERE plugin_id = %s AND tsv @@ to_tsquery('english', %s))", (pid, t)).fetchone()[0]
        if not hit:
            out.append(t)
    return out


def ask(conn, plugin, question, cursor=None, limit=None, k=8):
    r = resolve_plugin(conn, plugin)
    if r["status"] != "unique":
        return {"status": "plugin_" + r["status"], "resolution": r}
    pid = r["candidates"][0]["id"]
    resp = {"plugin": pid, "resolution": r, "question": question}
    absent = unseen_terms(conn, pid, question)
    mode = "enumerate" if ENUM_Q.search(question) else "lookup"
    resp["mode"] = mode
    sc = resolve_scope(conn, pid, question)
    resp["scope_resolution"] = sc
    if sc and sc["status"] == "resolved" and (mode == "enumerate" or re.search(r"\b(page|section)\b", question, re.I)):
        mode = resp["mode"] = "enumerate"
        scope = "files:" + "\n".join(sc["files"])
    else:
        scope = "settings"
    if mode == "enumerate":
        resp.update(enumerate_scope(conn, pid, scope, cursor, limit, question) if (cursor or limit)
                    else retrieve_all(conn, pid, scope, question))
        resp["terms_absent_from_docs"] = absent
        return resp
    resp.update(lookup(conn, pid, question, k, absent))
    return resp


def lookup(conn, pid, question, k=8, absent=None):
    """Plugin-scoped full-text top-k over indexed chunks. Never reported as complete (verdict `partial` unless nothing matches)."""
    absent = unseen_terms(conn, pid, question) if absent is None else absent
    st = plugin_status(conn, pid)
    q = " | ".join(dict.fromkeys(toks(question))) or "x"
    rows = conn.execute("""SELECT d.plugin_id, d.ord, d.path, d.source, d.doc_class, d.file_ord, d.n, d.heading_path, d.heading_line,
                                  d.line_start, d.line_end, d.lines_verified, d.text
                           FROM doc_chunks d JOIN chunks c ON c.plugin_id = d.plugin_id AND c.ord = d.ord
                           WHERE d.plugin_id = %s AND c.tsv @@ to_tsquery('english', %s)
                           ORDER BY ts_rank_cd(c.tsv, to_tsquery('english', %s)) DESC, d.file_ord, d.n LIMIT %s""",
                        (pid, q, q, max(1, min(int(k), 50)))).fetchall()
    items = [{"ord": r[1], "text": r[12], "citation": cite(st, _chunk_row(r)), "doc_class": r[4]} for r in map(tuple, rows)]
    comp = _verdicts(conn, st, pid, selection=("topk",), complete_selection=False, paged=False, files=sorted({i["citation"]["path"] for i in items}),
                     returned=len(items), question=question)
    dist = distinctive_terms(conn, pid, question)
    dabsent = [t for t in dist if t in absent]
    if not items or (dist and len(dabsent) / len(dist) >= 0.5):
        comp["verdicts"] = ["not_documented"] + [x for x in comp["verdicts"] if x not in ("partial", "not_documented")]
        comp["reasons"].append("the question's distinctive terms do not occur anywhere in this plugin's indexed documentation: " + ", ".join(dabsent or dist))
    elif dabsent:
        comp["reasons"].append(f"terms not found anywhere in this plugin's documentation: {dabsent}")
    return {"items": items, "next_cursor": None, "terms_absent_from_docs": absent, "completeness": comp}


def handle(conn, req):
    op = req.get("op")
    if op == "resolve":
        return resolve_plugin(conn, req["q"])
    if op == "files":
        return list_files(conn, req["plugin"], req.get("doc_class"))
    if op == "section":
        return get_section(conn, req["plugin"], req["path"], req.get("heading"), req.get("cursor"), req.get("limit"))
    if op == "enumerate":
        return enumerate_scope(conn, req["plugin"], req.get("scope", "settings"), req.get("cursor"), req.get("limit"), req.get("question"))
    if op == "all_pages":
        return retrieve_all(conn, req["plugin"], req.get("scope", "settings"), req.get("question"))
    if op == "ask":
        return ask(conn, req["plugin"], req["question"], req.get("cursor"), req.get("limit"))
    raise ValueError(f"unknown op {op!r}")


def connect(user=None, password=None, host=None, dbname=None, extra=""):
    """Read-only connection. Defaults come from the environment; the HTTP service passes its own (plugins_api) credentials."""
    import psycopg
    return psycopg.connect(host=host or os.environ.get("PGHOST", "db"), dbname=dbname or os.environ.get("PGDATABASE", "plugins"),
                           user=user or os.environ.get("PGUSER", "plugins_admin"),
                           password=password if password is not None else os.environ["POSTGRES_PASSWORD"], autocommit=True,
                           options=("-c default_transaction_read_only=on " + extra + " " + os.environ.get("PGEXTRA", "")).strip())


def main():
    conn = connect()
    for line in sys.stdin:
        if not line.strip():
            continue
        req = json.loads(line)
        try:
            out = handle(conn, req)
        except Exception as e:                      # one bad request must not abort a batch
            out = {"error": f"{type(e).__name__}: {e}"}
        out["_id"] = req.get("_id")
        print(json.dumps(out, ensure_ascii=False, default=str), flush=True)


if __name__ == "__main__":
    main()
