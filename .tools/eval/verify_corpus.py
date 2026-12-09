"""Audit a hygiene.py --emit corpus: invariants, random samples of dropped chunks per reason, and kept-but-suspicious scans.
Usage: python verify_corpus.py CHUNKS_JSONL [--per-reason N]"""
import json, os, random, re, sys, collections
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import hygiene as h

path = sys.argv[1]
N = int(sys.argv[sys.argv.index("--per-reason") + 1]) if "--per-reason" in sys.argv else 5
random.seed(11)
ids = set(); dup_ids = 0; n = kept = 0
bad = collections.Counter()
reservoir = collections.defaultdict(list); seen_reason = collections.Counter()
susp = collections.defaultdict(list)
for line in open(path, encoding="utf-8"):
    r = json.loads(line); n += 1
    if r["id"] in ids: dup_ids += 1
    ids.add(r["id"])
    t = r["text"]
    if r["keep"]:
        kept += 1
        if r["drop"] is not None: bad["keep with a drop reason"] += 1
        if len(t) < h.MIN_KEEP: bad["kept but < MIN_KEEP chars"] += 1
        fences = sum(1 for l in t.split("\n") if re.match(r"^\s{0,3}(```|~~~)", l))
        if fences % 2 and not t.rstrip().endswith("…"): bad["kept with unbalanced code fence"] += 1
        if "\x01" in t or "\x00" in t: bad["kept with internal marker leaked"] += 1
        last = (r["heading"][-1] if r["heading"] else "").lower()
        if len(last.split()) <= 5 and any(rx.search(last) for nm, rx in h.CATS if nm in ("license", "changelog", "contributing", "install", "support")):
            if not (h.MIXED.search(last)):
                susp["kept, heading looks like boilerplate"].append(r)
        letters = [c for c in t if c.isalpha()]
        if letters and sum(1 for c in letters if ord(c) >= 0x250 and not 0x1E00 <= ord(c) <= 0x1EFF) / len(letters) > 0.8:
            susp["kept, >80% non-Latin chunk"].append(r)
        w = [x.lower() for x in re.findall(r"[^\W\d_]+", t)]
        if len(w) >= 40:
            en = sum(x in h.EN_STOP for x in w) / len(w)
            best = max(sum(x in s for x in w) / len(w) for s in h.OTHER_STOP.values())
            if best >= 0.12 and best > 1.5 * en:
                susp["kept, chunk reads as another Latin language"].append(r)
    else:
        d = r["drop"]; seen_reason[d] += 1
        if len(reservoir[d]) < N: reservoir[d].append(r)
        else:
            j = random.randrange(seen_reason[d])
            if j < N: reservoir[d][j] = r
print(f"chunks {n:,}  kept {kept:,}  unique ids {len(ids):,}  duplicate ids {dup_ids}")
print("invariant violations:", dict(bad) or "none")
print("\nsuspicious kept chunks:", {k: len(v) for k, v in susp.items()} or "none")
for k, v in susp.items():
    for r in random.sample(v, min(3, len(v))):
        print(f"   [{k[:26]}] {r['plugin'][:16]} | {' > '.join(r['heading'])[-40:]} | {re.sub(chr(10)+'|\\s+', ' ', r['text'])[:70]}")
print("\nrandom samples of DROPPED chunks (check these are really noise):")
for d in sorted(reservoir, key=str):
    print(f"## {d}  ({seen_reason[d]:,} total)")
    for r in reservoir[d]:
        print(f"   {r['plugin'][:15]:15s} | {' > '.join(r['heading'])[-34:]:34s} | {re.sub(chr(10)+'|\\s+', ' ', r['text'])[:62]}")
