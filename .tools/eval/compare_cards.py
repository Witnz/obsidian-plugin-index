"""How close are cards from a candidate source to the reference cards? Yardstick: how close the two existing models are.

  python compare_cards.py CANDIDATE_TAG [REFERENCE_TAG=large] [YARDSTICK_TAG=glm] [--ids a,b,...]

Compares only plugins present in all three sets (or --ids). Agreement metrics per pair: needs_api_key, readme_quality,
token-Jaccard of features / summary / use_cases, list sizes, summary length. If candidate-vs-reference is about as good
as yardstick-vs-reference, the candidate is as consistent with the reference as the second model already is.
"""
import json, os, re, statistics, sys, collections
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from common import DATA

args = [a for a in sys.argv[1:] if not a.startswith("--")]
cand, ref, yard = (args + ["large", "glm"][len(args) - 1:])[:3] if args else (None, None, None)
if not cand:
    sys.exit(__doc__)
only = set(sys.argv[sys.argv.index("--ids") + 1].split(",")) if "--ids" in sys.argv else None


def load(tag):
    out = {}
    for line in open(os.path.join(DATA, "profiles", tag + ".jsonl"), encoding="utf-8"):
        r = json.loads(line)
        out[r["id"]] = r
    return out


def toks(x):
    s = " ".join(x) if isinstance(x, list) else (x or "")
    return set(re.findall(r"[a-z0-9]+", s.lower())) - set("a an the of to in and for with on it that is be can i want my your you this".split())


def jac(a, b):
    ta, tb = toks(a), toks(b)
    return len(ta & tb) / len(ta | tb) if ta | tb else 1.0


def pair(x, y, ids):
    m = collections.defaultdict(list)
    for i in ids:
        a, b = x[i], y[i]
        ra, rb = a.get("requirements") or {}, b.get("requirements") or {}
        m["needs_api_key =="].append(ra.get("needs_api_key") == rb.get("needs_api_key"))
        m["readme_quality =="].append(a.get("readme_quality") == b.get("readme_quality"))
        m["features jaccard"].append(jac(a.get("features"), b.get("features")))
        m["summary jaccard"].append(jac(a.get("summary"), b.get("summary")))
        m["use_cases jaccard"].append(jac(a.get("use_cases"), b.get("use_cases")))
    return {k: statistics.mean(v) for k, v in m.items()}


C, R, Y = load(cand), load(ref), load(yard)
ids = sorted(set(C) & set(R) & set(Y) & (only or set(C)))
print(f"{len(ids)} plugins in {cand}, {ref}, {yard}")
print("models in candidate:", dict(collections.Counter(C[i].get("model") for i in ids)))
a, b = pair(C, R, ids), pair(Y, R, ids)
print(f"\n{'metric':22s} {cand + ' vs ' + ref:>18s} {yard + ' vs ' + ref:>18s}")
for k in a:
    print(f"{k:22s} {a[k]:18.2f} {b[k]:18.2f}")
for name, S in ((cand, C), (ref, R), (yard, Y)):
    print(f"{name:8s} features/card {statistics.mean(len(S[i].get('features') or []) for i in ids):.1f}  "
          f"use_cases/card {statistics.mean(len(S[i].get('use_cases') or []) for i in ids):.1f}  "
          f"summary chars {statistics.mean(len(S[i].get('summary') or '') for i in ids):.0f}")
