"""Documentation-QA evaluation: can the current corpus + schema answer 'all options of plugin X' completely?
Read-only. Inputs: questions.jsonl, data/eval/docqa/fetch.json (plugin chunks + plugin-scoped dense/FTS ranks fetched
from the index), the local plugin sources (for gold labels and for the path metadata the DB lacks).
Strategies compared (what the API could return for one question):
  S1 hybrid top-5 chunks        S2 hybrid top-20 chunks        S3 top-5 +/-2 adjacent chunks
  S4 top-5 -> contiguous same-heading section (DB only)
  S5 closed rule on DB columns  : every chunk whose heading path says setting/option/configuration/preference
  S6 closed rule + path metadata: S5 plus every chunk of a file whose path says setting/config/option/preference
Metric: label recall = share of gold option labels (indexed ones) whose text occurs in the returned chunks.
"""
import collections, json, os, re, sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", ".."))
import hygiene as H

REPO = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
ROOT = os.path.join(REPO, "plugins")
OUT = os.path.join(REPO, "data", "eval", "docqa")
BOLD = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+\*\*([^*\n]{2,60}?)\*\*\s*[:\-–—]")
HEAD = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
SET_RX = re.compile(r"setting|option|configur|preference", re.I)
STOP = set("a an the and or of to in on for with my is it that this be as at by from how can do you your what are all does page settings setting options option configuration".split())
norm = lambda s: " " + re.sub(r"[^a-z0-9]+", " ", s.lower()).strip() + " "
def stem(w):
    return w[:-3] + "y" if w.endswith("ies") and len(w) > 4 else w[:-1] if w.endswith("s") and not w.endswith("ss") and len(w) > 3 else w


toks = lambda s: [stem(w) for w in re.findall(r"[a-z0-9]+", s.lower()) if w not in STOP and len(w) > 1]
NONUSER = re.compile(r"(^|/)(development|dev|contributing|releases?|changelog|internal)(/|$)|contributing|changelog", re.I)


def parse_h(h):
    h = (h or "").strip()
    return [] if h in ("", "{}") else [x.strip('"') for x in re.findall(r'"[^"]*"|[^,{}]+', h)]


def local_files(pid):
    fs = [f for f in H.corpus_files(ROOT, only={H._safe(pid)}) if f[0] == H._safe(pid)]
    return sorted(fs, key=lambda f: (f[0], H._FILE_ORDER[f[1]], f[2]))


def rel_of(path, pid):
    shard = os.path.relpath(path, ROOT).split(os.sep)[0]
    return os.path.relpath(path, os.path.join(ROOT, shard, H._safe(pid))).replace("\\", "/")


def all_bold_labels(path):
    return [b.group(1).strip() for ln in open(path, encoding="utf-8", errors="ignore").read(400000).split("\n") for b in [BOLD.match(ln)] if b]


def gold_labels(path):
    """bold-bullet labels under a heading that says settings/options/configuration (explicitly enumerated options only)"""
    out, cur = [], []
    for ln in open(path, encoding="utf-8", errors="ignore").read(400000).split("\n"):
        m = HEAD.match(ln)
        if m:
            lv = len(m.group(1)); cur = [c for c in cur if c[0] < lv] + [(lv, m.group(2))]; continue
        b = BOLD.match(ln)
        if b and any(SET_RX.search(c[1]) for c in cur):
            out.append(b.group(1).strip())
    return out


def align(pid, db):
    """Ordered text alignment of DB chunks to local kept chunks -> {ord: (path, n, src)}; also all local records."""
    boiler = set(json.load(open(os.path.join(REPO, "data", "boilerplate.json"))))
    seen, pp, recs = set(), collections.Counter(), []
    for _, src, path, fname in local_files(pid):
        r, _p = H._records(ROOT, H._safe(pid), src, path, fname, boiler, seen, pp, 0); recs += r
    kept = [r for r in recs if r["keep"]]
    meta, j = {}, 0
    for d in sorted((c for c in db if c["k"] == "chunk"), key=lambda c: c["o"]):
        k = j
        while k < len(kept) and kept[k]["text"] != d["t"]:
            k += 1
        if k < len(kept):
            meta[d["o"]] = {"path": kept[k]["path"], "n": kept[k]["n"], "src": kept[k]["source"]}; j = k + 1
    return meta, recs


def rrf(lists, k=60):
    s = collections.defaultdict(float)
    for l in lists:
        for r, o in enumerate(l, 1):
            s[o] += 1 / (k + r)
    return [o for o, _ in sorted(s.items(), key=lambda x: -x[1])]


def main():
    Q = [json.loads(l) for l in open(os.path.join(HERE, "questions.jsonl"), encoding="utf-8")]
    F = json.load(open(os.path.join(OUT, "fetch.json"), encoding="utf-8"))
    names = {p["id"]: p["name"] for p in json.load(open(os.path.join(REPO, "data", "repos.json"), encoding="utf-8"))}
    per_plugin = {}
    for p, db in F["chunks"].items():
        meta, recs = align(p, db)
        ch = {c["o"]: c for c in db if c["k"] == "chunk"}
        per_plugin[p] = {"ch": ch, "meta": meta, "recs": recs, "ords": sorted(ch)}
    results = []
    for q in Q:
        p = q["plugin"]; P = per_plugin[p]; ch, meta, ords = P["ch"], P["meta"], P["ords"]
        text = lambda sel: norm(" ".join(ch[o]["t"] for o in sel))
        # gold
        labels = {}
        files = local_files(p)
        if q["gold"] == "labels":
            for _, src, path, fn in files:
                for l in gold_labels(path):
                    labels.setdefault(norm(l), (l, rel_of(path, p)))
        labels2 = dict(labels)       # G2: G1 plus every bold-bullet label in files whose PATH says settings/config/option
        if q["gold"] == "labels":
            for _, src, path, fn in files:
                if re.search(r"setting|config|option|preference", rel_of(path, p), re.I):
                    for l in all_bold_labels(path):
                        labels2.setdefault(norm(l), (l, rel_of(path, p)))
        elif q["gold"].startswith("file:"):
            want = q["gold"][5:]
            for _, src, path, fn in files:
                rel = rel_of(path, p)
                if rel == want:
                    for l in gold_labels(path):
                        labels.setdefault(norm(l), (l, rel))
        alltext = text(ords)
        if q["gold"].startswith("file:"): labels2 = dict(labels)
        indexed = {k: v for k, v in labels.items() if k in alltext}
        indexed2 = {k: v for k, v in labels2.items() if k in alltext}
        rk = F["rank"][q["qid"]]
        hyb = rrf([rk["dense"], rk["fts"]])
        strat = {}
        strat["S1_top5"] = hyb[:5]
        strat["S2_top20"] = hyb[:20]
        adj = set()
        for o in hyb[:5]:
            adj |= {x for x in range(o - 2, o + 3) if x in ch}
        strat["S3_top5_adjacent"] = sorted(adj)
        sec = set()
        key = lambda o: tuple(parse_h(ch[o]["h"])[:2])
        for o in hyb[:5]:
            lo = hi = o
            while lo - 1 in ch and key(lo - 1) == key(o): lo -= 1
            while hi + 1 in ch and key(hi + 1) == key(o): hi += 1
            sec |= set(range(lo, hi + 1))
        strat["S4_top5_sections"] = sorted(sec)
        strat["S5_heading_rule"] = [o for o in ords if SET_RX.search(" ".join(parse_h(ch[o]["h"])))]
        scope_info = None
        if q["type"] == "enumerate_scope":   # scope resolution: question tokens vs file stem (path) or root heading (DB only)
            qt = set(toks(q["question"])) - set(toks(names[p]))
            def score(words): return len(qt & set(toks(words)))
            by_h = collections.defaultdict(list)
            for o in ords: by_h[(parse_h(ch[o]["h"]) or [""])[0]].append(o)
            stems = lambda f: os.path.splitext(os.path.basename(f))[0].replace("-", " ").replace("_", " ")
            by_p = collections.defaultdict(list)
            for o in ords:
                if o in meta: by_p[meta[o]["path"]].append(o)
            def pick(groups, label):      # every group tied at the top score is returned (ties are reported, not guessed)
                sc = {g: score(label(g)) for g in groups}; top = max(sc.values(), default=0)
                return [g for g, v in sc.items() if v == top] if top else []
            hs, ps_ = pick(by_h, lambda h: h), pick(by_p, stems)
            strat["S5_heading_rule"] = sorted(o for h in hs for o in by_h[h])
            strat["S6_path_rule"] = sorted(o for f in ps_ for o in by_p[f])
            scope_info = {"heading_candidates": hs, "path_candidates": ps_}
        else:
            fset = {f for f in {m["path"] for m in meta.values()} if re.search(r"setting|config|option|preference", f, re.I)}
            s6 = set(strat["S5_heading_rule"]) | {o for o in ords if o in meta and meta[o]["path"] in fset}
            strat["S6_path_rule"] = sorted(s6)
        # abstention (missing documentation): content tokens of the question must exist somewhere in the plugin docs
        content = [w for w in toks(q["question"]) if w not in set(toks(names[p])) and w not in {"configuration", "options", "settings", "setting", "option"}]
        absent = [w for w in content if f" {w} " not in alltext]
        row = {"qid": q["qid"], "type": q["type"], "plugin": p, "gold_labels": len(labels), "gold_indexed": len(indexed), "gold2": len(labels2), "gold2_indexed": len(indexed2),
               "gold_not_indexed": [v[0] for k, v in labels.items() if k not in alltext][:10],
               "plugin_chunks": len(ords), "path_meta_coverage": round(len(meta) / max(1, len(ords)), 3), "unseen_terms": absent, "scope": scope_info, "strategies": {}}
        for name, sel in strat.items():
            t = text(sel)
            found = [k for k in indexed if k in t]
            nonuser = sum(1 for o in sel if o in meta and NONUSER.search(meta[o]["path"]))
            row["strategies"][name] = {"chunks": len(sel), "chars": sum(len(ch[o]["t"]) for o in sel),
                                       "recall": round(len(found) / len(indexed), 3) if indexed else None,
                                       "found": len(found),
                                       "recall_g2": round(sum(1 for k in indexed2 if k in t) / len(indexed2), 3) if indexed2 else None, "files_touched": len({meta[o]["path"] for o in sel if o in meta}),
                                       "nonuser_doc_chunks": nonuser,
                                       "missing_labels": [indexed[k][0] for k in indexed if k not in t][:8]}
        results.append(row)
    json.dump(results, open(os.path.join(OUT, "docqa_results.json"), "w", encoding="utf-8"), indent=1, ensure_ascii=False)
    # summary
    print(f"{'qid':36s}{'gold/idx':>9s} " + " ".join(f"{s:>10s}" for s in ["S1","S2","S3","S4","S5","S6"]) + "   (recall G1/G2)")
    for r in results:
        if r["type"] not in ("enumerate_all", "enumerate_scope"): continue
        cells = []
        for s in ["S1_top5", "S2_top20", "S3_top5_adjacent", "S4_top5_sections", "S5_heading_rule", "S6_path_rule"]:
            v = r["strategies"][s]["recall"]; v2 = r["strategies"][s]["recall_g2"]; cells.append(f"{(v if v is not None else float('nan')):.2f}/{(v2 if v2 is not None else float('nan')):.2f}")
        print(f"{r['qid']:36s}{r['gold_labels']:>4d}/{r['gold_indexed']:<4d}" + " ".join(cells))
    for r in results:
        if r["type"] in ("undocumented_option", "no_settings_docs"):
            print(r["qid"], "chunks", r["plugin_chunks"], "unseen terms", r["unseen_terms"], {s: v["chunks"] for s, v in r["strategies"].items()})


if __name__ == "__main__":
    main()
