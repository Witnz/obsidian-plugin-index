"""Evaluation of the documentation retrieval API (deploy/vps/api/docapi.py) against the database.

Runs the API in the ingest image on the database host (read-only connection) and scores:
  A  the original 16 questions (docqa/questions.jsonl; gold = bold-bullet labels, as in the baseline report)
  B1 independent enumeration questions: new plugins, gold = heading-structure labels (H3/H4 under a settings-like heading) - a cue the
     API rule and the A-gold do not use
  B3 identity resolution, B4 README-only plugins, B5 hygiene-excluded settings files, B6 implementation questions
  B7 section reconstruction (exact sequence equality with the hygiene output) and citation line checks
usage: docapi_eval.py <search_path or ''> <out.json>      (ssh goes through the caller's SSH_ASKPASS; env: DOCS_SSH_HOST = ssh alias of the host, DOCS_ENV_FILE = its env file)"""
import collections, json, os, random, re, subprocess, sys, tempfile, uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", ".."))
sys.path.insert(0, os.path.join(HERE, "..", "..", "ci"))
import hygiene as H
import provenance as P
from docqa_eval import local_files, rel_of, all_bold_labels, gold_labels, ROOT, SET_RX, HEAD, BOLD

SEARCH_PATH, OUT = sys.argv[1], sys.argv[2]
REPO = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
INV = os.environ["INV_DIR"]        # inventory directory built by ci/build_inventory.py
random.seed(7)
nk = lambda s: re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def run_api(reqs):
    """One container run, requests on stdin (JSON lines), responses on stdout."""
    d = tempfile.gettempdir(); ap = os.path.join(d, "ap_%s.cmd" % uuid.uuid4().hex)
    open(ap, "w").write("@echo off\r\nrbw get warden\r\n")
    env = dict(os.environ, SSH_ASKPASS=ap, SSH_ASKPASS_REQUIRE="force", DISPLAY="x")
    extra = f"-e 'PGEXTRA=-c search_path={SEARCH_PATH}'" if SEARCH_PATH else ""
    cmd = ("sudo docker run --rm -i --network obsidian-index_default --env-file " + os.environ["DOCS_ENV_FILE"] + " -e PGHOST=db "
           f"{extra} --entrypoint python obsidian-index-ingest:prov-test -I /app/docapi.py")
    data = "".join(json.dumps({**r, "_id": i}, ensure_ascii=False) + "\n" for i, r in enumerate(reqs)).encode("utf-8")
    try:
        p = subprocess.run(["ssh", "-o", "ConnectTimeout=20", os.environ["DOCS_SSH_HOST"], cmd], input=data, capture_output=True, timeout=3000, env=env)
    finally:
        os.remove(ap)
    if p.returncode:
        raise SystemExit(p.stderr.decode()[-800:])
    out = {}
    for l in p.stdout.decode("utf-8").splitlines():
        if l.startswith("{"):
            r = json.loads(l); out[r.pop("_id")] = r
    return [out.get(i, {"error": "no response"}) for i in range(len(reqs))]


def heading_gold(pid):
    """Independent gold: titles of H3/H4 (and H2 under an H1) headings nested under a settings-like heading, any file."""
    labels, files = {}, 0
    for _p, src, path, fn in local_files(pid):
        rel = rel_of(path, pid)
        lines = open(path, encoding="utf-8", errors="ignore").read(400000).splitlines()
        fence, stack = False, None
        for ln in lines:
            if re.match(r"^\s{0,3}(```|~~~)", ln):
                fence = not fence; continue
            m = None if fence else HEAD.match(ln)
            if not m:
                continue
            lvl, txt = len(m.group(1)), m.group(2).strip()
            if stack is not None and lvl <= stack:
                stack = None
            if stack is not None and lvl > stack and lvl <= stack + 2:
                t = re.sub(r"[`*_]|\[([^\]]*)\]\([^)]*\)", lambda mm: mm.group(1) or "", txt).strip()
                if 2 <= len(t) <= 60:
                    labels.setdefault(nk(t), (t, rel))
            elif stack is None and SET_RX.search(txt) and lvl <= 3:
                stack = lvl
    return labels


def main():
    res = {"A": [], "B1": [], "B3": {}, "B4": [], "B5": [], "B6": [], "B7": {}}
    Q = [json.loads(l) for l in open(os.path.join(HERE, "questions.jsonl"), encoding="utf-8")]
    reqs, meta = [], []

    # ---- A: the 16 baseline questions through ask() (resolve + route + retrieve_all) -------------------------------
    for q in Q:
        reqs.append({"op": "ask", "plugin": q["plugin"], "question": q["question"]}); meta.append(("A", q))
        if q["type"] == "enumerate_scope":
            f = q["gold"][5:]
            reqs.append({"op": "enumerate", "plugin": q["plugin"], "scope": "file:" + f, "limit": 500}); meta.append(("A-file", q))

    # ---- B1: independent enumeration questions ------------------------------------------------------------------------
    used = {q["plugin"] for q in Q}
    inv_idx = json.load(open(os.path.join(INV, "inventory-index.json")))["plugins"]
    cands = sorted(p for p, e in inv_idx.items() if e["files"] >= 3 and p not in used)
    random.shuffle(cands)
    b1 = []
    for pid in cands:
        g = heading_gold(pid)
        if 8 <= len(g) <= 80:
            b1.append((pid, g))
        if len(b1) == 12:
            break
    names = {}
    for pid, g in b1:
        reqs.append({"op": "resolve", "q": pid}); meta.append(("B1-resolve", pid))
        reqs.append({"op": "all_pages", "plugin": pid, "scope": "settings", "question": "What are all the configuration options for " + pid + "?"}); meta.append(("B1", (pid, g)))
        reqs.append({"op": "all_pages", "plugin": pid, "scope": "all"}); meta.append(("B1-all", pid))

    # ---- B3: identity ------------------------------------------------------------------------------------------------------
    repos = json.load(open(os.path.join(REPO, "data", "repos.json"), encoding="utf-8"))
    byn = collections.defaultdict(set)
    for e in repos:
        byn[nk(e["name"])].add(e["id"]); byn[nk(e["id"])].add(e["id"])
    amb = sorted(k for k, v in byn.items() if len(v) > 1)
    uniq = sorted((e for e in repos if len(byn[nk(e["name"])]) == 1 and len(byn[nk(e["id"])]) == 1), key=lambda e: e["id"])
    random.shuffle(uniq)
    id_tests = [("name", e["name"], e["id"]) for e in uniq[:25]] + [("id", e["id"], e["id"]) for e in uniq[25:40]]
    id_tests += [("variant", re.sub(r"[-_ ]", " ", e["name"]).upper(), e["id"]) for e in uniq[40:55]]
    id_tests += [("ambiguous", k, None) for k in amb[:15]]
    id_tests += [("fake", x, None) for x in ("Quantum Flux Planner", "zzzz-not-a-plugin", "Obsidian Foo Bar Baz 9000", "x")]
    for kind, qstr, exp in id_tests:
        reqs.append({"op": "resolve", "q": qstr}); meta.append(("B3", (kind, qstr, exp)))

    # ---- B4: README-only plugins -----------------------------------------------------------------------------------------------
    ro = sorted(p for p, e in inv_idx.items() if e["files"] == 1)
    random.shuffle(ro)
    ro = [p for p in ro if p in used or True][:12]
    for pid in ro:
        reqs.append({"op": "ask", "plugin": pid, "question": f"What are all the configuration options for {pid}?"}); meta.append(("B4", pid))

    # ---- B5: settings-like files wholly excluded in hygiene ---------------------------------------------------------------
    ex = []
    for pid in sorted(inv_idx):
        if len(ex) >= 40: break
        import gzip
        inv = json.loads(gzip.decompress(open(os.path.join(INV, pid[0].lower() if pid[0].isalnum() else "_", pid + ".json.gz"), "rb").read()))
        gone = [f["path"] for f in inv["files"] if f["embed_status"] == "excluded" and f["doc_class"] == "user" and re.search(SET_RX, f["path"])
                and set(f["excluded"]) - {"non-latin", "non-english"}]
        kept_any = any(f["chunks_indexed"] for f in inv["files"])
        if gone and kept_any and inv["status"] == "verified":
            ex.append((pid, gone))
    random.shuffle(ex)
    for pid, gone in ex[:10]:
        reqs.append({"op": "ask", "plugin": pid, "question": f"What are all the settings for {pid}?"}); meta.append(("B5", (pid, gone)))

    # ---- B6: implementation questions ------------------------------------------------------------------------------------------------
    for pid, qq in [("tasknotes", "Which class implements the task update service internally?"), ("quickadd", "How is the macro engine implemented under the hood?"),
                    ("journals", "What undocumented hidden options exist in the source code?"), ("zotlit", "What is the algorithm used for citation matching internally?"),
                    ("obsidian-banners", "What functions in the source code render the banner?")]:
        reqs.append({"op": "ask", "plugin": pid, "question": qq}); meta.append(("B6", (pid, qq)))

    # ---- B7: reconstruction -----------------------------------------------------------------------------------------------------------------
    rec_files = []
    pool = [p for p in sorted(inv_idx) if inv_idx[p]["files"] >= 2 and inv_idx[p]["status"] == "verified"]
    random.shuffle(pool)
    for pid in pool[:80]:
        inv = json.loads(gzip.decompress(open(os.path.join(INV, pid[0].lower() if pid[0].isalnum() else "_", pid + ".json.gz"), "rb").read()))
        fs = [f for f in inv["files"] if f["chunks_indexed"] >= 3]
        if fs:
            f = random.choice(fs)
            rec_files.append((pid, f))
        if len(rec_files) >= 50: break
    for pid, f in rec_files:
        reqs.append({"op": "section", "plugin": pid, "path": f["path"], "limit": 500}); meta.append(("B7", (pid, f)))

    print("requests", len(reqs), flush=True)
    resp = run_api(reqs)
    json.dump({"meta": [(m[0], str(m[1])[:200]) for m in meta], "resp_sizes": [len(json.dumps(r)) for r in resp]}, open(OUT + ".raw.json", "w"))

    # ---------------------------------------------------------------- scoring
    def text_of(items):
        return nk(" ".join(" ".join(i["citation"]["heading_path"]) + " " + i["text"] for i in items))

    def verdict_set(r):
        return set((r.get("completeness") or {}).get("verdicts", [])) or {r.get("status", "?")}

    allitems = {}
    for (tag, m), r in zip(meta, resp):
        if tag == "B1-all":
            allitems[m] = r
    for (tag, m), r in zip(meta, resp):
        if tag == "A":
            q = m
            res["A"].append(({"qid": q["qid"], "type": q["type"], "verdicts": sorted(verdict_set(r)),
                              "returned": r.get("returned", len(r.get("items", []))), "mode": r.get("mode"), "status": r.get("status"),
                              "indexed_complete": (r.get("completeness") or {}).get("indexed_complete"),
                              "absent_terms": r.get("terms_absent_from_docs")}, r))
    # gold for A uses the baseline harness's label sets (recomputed here from the local sources)
    from docqa_eval import gold_labels as gl
    def a_gold(q):
        files = local_files(q["plugin"])
        lab = {}
        for _p, src, path, fn in files:
            rel = rel_of(path, q["plugin"])
            rels = re.search(r"setting|config|option|preference", rel, re.I)
            labs = all_bold_labels(path) if rels else gl(path)
            for l in labs:
                lab.setdefault(nk(l), l)
        return lab
    A = []
    for row, r in res["A"]:
        q = next(x for x in Q if x["qid"] == row["qid"])
        if q["type"] == "enumerate_all":
            gold = a_gold(q)
            txt = text_of(r.get("items", []))
            row["gold"] = len(gold)
            row["recall_vs_returned"] = round(sum(1 for k in gold if k in txt) / max(1, len(gold)), 3)
        A.append(row)
    res["A"] = A
    # file-scope questions
    for (tag, m), r in zip(meta, resp):
        if tag == "A-file":
            gold = [l for _p, src, path, fn in local_files(m["plugin"]) if rel_of(path, m["plugin"]) == m["gold"][5:] for l in all_bold_labels(path)]
            txt = text_of(r.get("items", []))
            res["A"].append({"qid": m["qid"] + "@file-scope", "type": "enumerate_file", "returned": len(r.get("items", [])),
                             "recall_vs_returned": round(sum(1 for l in gold if nk(l) in txt) / max(1, len(gold)), 3), "gold": len(gold),
                             "verdicts": sorted(verdict_set(r)), "indexed_complete": (r.get("completeness") or {}).get("indexed_complete")})
    # B1: labels are headings, so presence is judged on heading path elements (incidental text matches would inflate the denominator)
    hp = lambda items: {(i["citation"]["path"], nk(h)) for i in items for h in i["citation"]["heading_path"]}
    for (tag, m), r in zip(meta, resp):
        if tag == "B1":
            pid, g = m
            allh, selh = hp(allitems[pid].get("items", [])), hp(r.get("items", []))
            indexed = {k for k, (t, rel) in g.items() if (rel, k) in allh}          # the label's own file must hold it as a heading
            found = {k for k in indexed if (g[k][1], k) in selh}
            comp = r.get("completeness", {})
            res["B1"].append({"plugin": pid, "gold": len(g), "gold_indexed_as_heading": len(indexed), "recall": round(len(found) / max(1, len(indexed)), 3),
                              "returned_chunks": r.get("returned"), "plugin_chunks": allitems[pid].get("total_chunks"),
                              "indexed_complete": comp.get("indexed_complete"), "verdicts": comp.get("verdicts"),
                              "missed_examples": [g[k] for k in sorted(indexed - found)[:5]]})
    # B3
    ok = collections.Counter()
    for (tag, m), r in zip(meta, resp):
        if tag == "B3":
            kind, qstr, exp = m
            st = r.get("status")
            if kind in ("name", "id", "variant"):
                good = st == "unique" and r["candidates"][0]["id"] == exp
            elif kind == "ambiguous":
                good = st == "ambiguous" or (st == "unique" and bool(r.get("lower_tier_matches")))
                if st == "ambiguous": ok[("ambiguous_same_tier", True)] += 1
                elif good: ok[("ambiguous_resolved_by_tier_with_alternatives_listed", True)] += 1
            else:
                good = st == "not_found"
            ok[(kind, good)] += 1
    res["B3"] = {k: {"ok": ok[(k, True)], "n": ok[(k, True)] + ok[(k, False)]} for k in ("name", "id", "variant", "ambiguous", "fake")}
    res["B3"]["detail"] = {k: ok[(k, True)] for k in ("ambiguous_same_tier", "ambiguous_resolved_by_tier_with_alternatives_listed")}
    # B4 / B5 / B6
    for (tag, m), r in zip(meta, resp):
        c = r.get("completeness", {})
        if tag == "B4":
            res["B4"].append({"plugin": m, "verdicts": c.get("verdicts"), "returned": r.get("returned", len(r.get("items", []))), "notes": c.get("scope_notes")})
        elif tag == "B5":
            pid, gone = m
            listed = {e["path"] for e in c.get("user_docs_excluded_elsewhere", [])} | {e["path"] for e in c.get("excluded_in_scope", [])}
            res["B5"].append({"plugin": pid, "known_excluded_settings_files": gone, "detected": sorted(set(gone) & listed), "verdicts": c.get("verdicts"),
                              "all_detected": set(gone) <= listed})
        elif tag == "B6":
            res["B6"].append({"plugin": m[0], "question": m[1], "verdicts": c.get("verdicts"), "flagged": "implementation_unverifiable" in (c.get("verdicts") or [])})
    # B7 reconstruction: the returned chunk texts must equal the inventory's kept chunks of that file, in order (sha256)
    import hashlib
    sha = lambda t: hashlib.sha256(t.replace("\x00", "").encode("utf-8")).hexdigest()
    seq_ok = n = 0
    mism = []
    for (tag, m), r in zip(meta, resp):
        if tag != "B7":
            continue
        pid, f = m
        got = [sha(i["text"]) for i in r.get("items", [])]
        want = [c["sha"] for c in f["chunks"] if c["keep"]]
        n += 1
        same = got == want and r.get("next_cursor") is None
        seq_ok += same
        if not same:
            mism.append({"plugin": pid, "path": f["path"], "got": len(got), "want": len(want)})
    res["B7"] = {"files": n, "exact_sequence_equal": seq_ok, "mismatches": mism[:10]}
    json.dump(res, open(OUT, "w"), indent=1, ensure_ascii=False)
    print(json.dumps({k: (v if k in ("B3", "B7") else len(v)) for k, v in res.items()}, indent=1)[:1500])


if __name__ == "__main__":
    main()
