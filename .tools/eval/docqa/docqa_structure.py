"""Structural checks for documentation retrieval (read-only): identity, path recoverability, heading integrity,
section reconstruction loss, documented-but-unindexed files. Inputs: data/repos.json, local plugin sources,
data/eval/docqa/sample160.json (DB chunks of 160 random plugins) and fetch.json (chunks of the QA plugins)."""
import collections, json, os, re, sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", ".."))
import hygiene as H
from docqa_eval import align, local_files, parse_h, rel_of, ROOT, OUT, NONUSER

REPOS = json.load(open(os.path.join(os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..")), "data", "repos.json"), encoding="utf-8"))
res = {}

# A. identity -------------------------------------------------------------------------------------------------
n = lambda s: re.sub(r"[^a-z0-9]+", "", s.lower())
tiers = [collections.defaultdict(set) for _ in range(3)]
for p in REPOS:
    tiers[0][n(p["id"])].add(p["id"]); tiers[1][n(p["name"])].add(p["id"]); tiers[2][n(p["repo"].split("/")[-1])].add(p["id"])
def resolve(q):
    for t in tiers:
        c = t.get(n(q))
        if c: return sorted(c)
    return []
ok = amb = bad = 0
for p in REPOS:
    for q in (p["name"], p["id"]):
        r = resolve(q); ok += r == [p["id"]]; amb += (p["id"] in r and len(r) > 1); bad += p["id"] not in r
res["identity"] = {"queries": 2 * len(REPOS), "unique_correct": ok, "ambiguous_contains_correct": amb, "wrong_or_none": bad,
                   "tasknotes_siblings": sorted(i for i in (p["id"] for p in REPOS) if i.startswith("tasknotes")),
                   "alias_taskNotes": resolve("TaskNotes")}

# B. path recoverability + file-boundary inference on 160 random plugins ----------------------------------------
S = json.load(open(os.path.join(OUT, "sample160.json"), encoding="utf-8"))
by = collections.defaultdict(list)
for r in S: by[r["p"]].append(r)
tot = al = tp = fp = fn = 0; empty_h = 0; one_file_per_root = 0
for pid, rows in by.items():
    db = [{"o": r["o"], "k": "chunk", "h": r["h"], "t": r["t"]} for r in rows]
    meta, recs = align(pid, db)
    tot += len(db); al += len(meta)
    seq = [r for r in sorted(rows, key=lambda r: r["o"])]
    paths = [meta.get(r["o"], {}).get("path") for r in seq]
    roots = [(parse_h(r["h"]) or [""])[0] for r in seq]
    empty_h += sum(1 for r in seq if not parse_h(r["h"]))
    rp = collections.defaultdict(set)
    for p_, h in zip(paths, roots):
        if p_: rp[h].add(p_)
    one_file_per_root += all(len(v) == 1 for v in rp.values())
    for i in range(1, len(seq)):
        if paths[i] and paths[i - 1]:
            t, f = paths[i] != paths[i - 1], roots[i] != roots[i - 1]
            tp += t and f; fp += f and not t; fn += t and not f
res["path_recovery"] = {"plugins": len(by), "db_chunks": tot, "aligned_to_source_path": al,
                        "boundary_precision": round(tp / (tp + fp), 3), "boundary_recall": round(tp / (tp + fn), 3),
                        "plugins_where_root_heading_identifies_one_file": one_file_per_root, "empty_heading_chunks": empty_h}

# C. reconstruction fidelity of settings-ish files in the QA plugins ---------------------------------------------
F = json.load(open(os.path.join(OUT, "fetch.json"), encoding="utf-8"))
rec_stats = {}
for pid, db in F["chunks"].items():
    meta, recs = align(pid, db)
    files = collections.defaultdict(lambda: {"kept": 0, "dropped": collections.Counter(), "chunks": 0})
    for r in recs:
        if not re.search(r"setting|config|option|preference", r["path"], re.I): continue
        f = files[r["path"]]; f["chunks"] += 1
        if r["keep"]: f["kept"] += len(r["text"])
        else: f["dropped"][r["drop"]] += len(r["text"])
    if files:
        rec_stats[pid] = {"settings_files": len(files), "kept_chars": sum(f["kept"] for f in files.values()),
                          "dropped_chars": {k: sum(f["dropped"][k] for f in files.values()) for k in {k for f in files.values() for k in f["dropped"]}},
                          "files_with_nothing_indexed": [p for p, f in files.items() if f["kept"] == 0]}
res["settings_file_loss"] = rec_stats

# D. doc class: share of a plugin's indexed chunks that come from developer/release docs ------------------------
cls = {}
for pid, db in F["chunks"].items():
    meta, _ = align(pid, db)
    if len(meta) > 50:
        cls[pid] = {"chunks": len(meta), "nonuser_path_chunks": sum(1 for m in meta.values() if NONUSER.search(m["path"]))}
res["doc_class_share"] = cls

# E. documented-but-unindexed files among popular plugins ------------------------------------------------------------
boiler = set(json.load(open(os.path.join(os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..")), "data", "boilerplate.json"))))
pop = sorted(REPOS, key=lambda p: -(p.get("installations") or 0))[:1500]
files_n = files_lost = 0; reasons = collections.Counter(); examples = []
for p in pop:
    for _, src, path, fname in local_files(p["id"]):
        rel = rel_of(path, p["id"])
        if not re.search(r"setting|config|option|preference", rel, re.I): continue
        r, _p = H._records(ROOT, H._safe(p["id"]), src, path, fname, boiler, set(), collections.Counter(), 0)
        files_n += 1
        if r and not any(x["keep"] for x in r):
            files_lost += 1; reasons.update(x["drop"] for x in r)
            if len(examples) < 8: examples.append((p["id"], rel, dict(collections.Counter(x["drop"] for x in r))))
res["unindexed_settings_files_popular1500"] = {"settings_ish_files": files_n, "files_with_zero_indexed_chunks": files_lost, "drop_reasons": dict(reasons), "examples": examples}

json.dump(res, open(os.path.join(OUT, "docqa_structure.json"), "w", encoding="utf-8"), indent=1, ensure_ascii=False)
print(json.dumps(res, indent=1, ensure_ascii=False)[:6000])
