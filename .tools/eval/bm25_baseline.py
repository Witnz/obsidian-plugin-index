"""BM25 keyword baseline over the kept chunks, scored on eval/queries.jsonl at plugin level. No dependencies.
Usage: python bm25_baseline.py CHUNKS_JSONL [--cards]   (--cards also adds the plugin card text as a document)
Metrics: recall@k = share of queries with >=1 relevant plugin in the top k plugins; MRR = mean 1/rank of the first relevant plugin."""
import json, math, re, sys, collections, os

K1, B = 1.5, 0.75
TOK = re.compile(r"[a-z0-9]+")
STOP = set("a an the and or of to in on for with my i me is it that this be as at by from how can do you your want need like when".split())


def toks(s):
    return [w for w in TOK.findall(s.lower()) if w not in STOP and len(w) > 1]


def load_docs(path, with_cards):
    docs = []                                   # (plugin, tokens)
    for l in open(path, encoding="utf-8"):
        r = json.loads(l)
        if not r.get("keep", True):
            continue
        head = " ".join(r["heading"]) if isinstance(r["heading"], list) else r["heading"]
        docs.append((r["plugin"], toks(r["plugin"].replace("-", " ") + " " + head + " " + r["text"])))
    if with_cards:
        cards = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "data", "profiles", "merged.jsonl")
        for l in open(cards, encoding="utf-8"):
            c = json.loads(l)
            t = " ".join([c["id"].replace("-", " "), c.get("summary", ""), " ".join(c.get("features", [])), " ".join(c.get("use_cases", []))])
            docs.append((c["id"], toks(t)))
    return docs


def main():
    path = sys.argv[1]
    docs = load_docs(path, "--cards" in sys.argv)
    N = len(docs)
    avgdl = sum(len(t) for _, t in docs) / N
    df = collections.Counter()
    inv = collections.defaultdict(list)         # term -> [(doc idx, tf)]
    for i, (_, t) in enumerate(docs):
        for w, f in collections.Counter(t).items():
            df[w] += 1
            inv[w].append((i, f))
    idf = {w: math.log(1 + (N - n + 0.5) / (n + 0.5)) for w, n in df.items()}
    qs = [json.loads(l) for l in open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "queries.jsonl"), encoding="utf-8")]
    hits = {1: 0, 3: 0, 5: 0, 10: 0, 20: 0}
    rr, miss = 0.0, []
    for q in qs:
        score = collections.defaultdict(float)
        for w in set(toks(q["query"])):
            for i, f in inv.get(w, ()):
                dl = len(docs[i][1])
                score[i] += idf[w] * f * (K1 + 1) / (f + K1 * (1 - B + B * dl / avgdl))
        best = {}                               # plugin score = best chunk score (max-pooling)
        for i, s in score.items():
            p = docs[i][0]
            if s > best.get(p, 0):
                best[p] = s
        ranked = [p for p, _ in sorted(best.items(), key=lambda x: -x[1])]
        rel = set(q["relevant"])
        first = next((r for r, p in enumerate(ranked, 1) if p in rel), None)
        for k in hits:
            if first and first <= k:
                hits[k] += 1
        rr += 1 / first if first else 0
        if not first or first > 10:
            miss.append((q["qid"], q["query"][:60], first))
    n = len(qs)
    print(f"docs {N:,}  queries {n}")
    print("recall@k  " + "  ".join(f"@{k} {100*v/n:.0f}%" for k, v in hits.items()) + f"   MRR {rr/n:.3f}")
    print("misses (rank>10 or none):", miss)


main()
