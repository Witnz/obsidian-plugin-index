"""Verify profile cards: parse, schema, staleness, grounding. Optionally prune bad cards so a resume redoes them.

  python verify_profiles.py large glm            # report only
  python verify_profiles.py large glm --prune    # drop invalid/stale lines (backup kept) so profile.py regenerates them
  python verify_profiles.py gw --prune --ids a,b # CI: look at (and prune) only these plugins, keep every other line untouched.
                                                 # Without --ids a plugin whose README is not on disk counts as stale and is
                                                 # pruned, which on a runner (only the batch's READMEs present) would wipe the cards.
"""
import re, shutil, sys
from common import *
from profile import card_input, source_hash, PROFILES

argv = sys.argv[1:]
IDS = None
if "--ids" in argv:
    k = argv.index("--ids")
    IDS = {i for i in argv[k + 1].split(",") if i}
    del argv[k : k + 2]
tags = [a for a in argv if not a.startswith("--")] or ["large", "glm"]
PRUNE = "--prune" in argv
KEYS = {"id", "summary", "problem", "features", "use_cases", "requirements", "readme_quality"}
REQ = {"desktop_only", "needs_api_key", "external_service", "needs_other_plugins"}
repos = [e for e in load_json(jpath("repos.json"), []) if e.get("exists") and not e.get("archived") and e.get("readmeName")]
cur = {e["id"]: e for e in repos}
inputs = {}


def problems(r):
    p = []
    if not KEYS <= set(r):
        p.append("missing keys " + ",".join(sorted(KEYS - set(r))))
        return p
    if not (isinstance(r["summary"], str) and r["summary"].strip()): p.append("empty summary")
    if not (isinstance(r["problem"], str) and r["problem"].strip()): p.append("empty problem")
    f, u = r["features"], r["use_cases"]
    if not (isinstance(f, list) and len(f) <= 6 and all(isinstance(x, str) for x in f)): p.append("bad features")
    if not (isinstance(u, list) and 1 <= len(u) <= 5 and all(isinstance(x, str) and x.strip() for x in u)): p.append("bad use_cases")
    if r["readme_quality"] not in ("good", "thin", "empty"): p.append("bad readme_quality")
    q = r["requirements"]
    if not (isinstance(q, dict) and REQ <= set(q)): p.append("bad requirements")
    elif not isinstance(q["needs_api_key"], bool): p.append("needs_api_key not bool")
    return p


def grounded(r, c):
    """Share of feature words that appear in the source text; low = likely invented."""
    src = (c["description"] + " " + c["readme_excerpt"] + " " + c["name"]).lower()
    ws = [w for x in r["features"] for w in re.findall(r"[a-z]{4,}", x.lower())]
    return sum(w in src for w in ws) / len(ws) if ws else 1.0


for tag in tags:
    path = os.path.join(PROFILES, f"{tag}.jsonl")
    lines = open(path, encoding="utf-8").read().split("\n")
    bad_parse, schema, stale, low, dupes, keep, other = 0, [], 0, [], 0, {}, []
    for ln in lines:
        if not ln.strip():
            continue
        try:
            r = json.loads(ln)
        except Exception:
            bad_parse += 1
            continue
        if IDS is not None and r.get("id") not in IDS:
            other.append(ln)                    # outside the requested scope: neither judged nor pruned
            continue
        if r.get("id") in keep: dupes += 1
        keep[r.get("id")] = (ln, r)
    good = {}
    for pid, (ln, r) in keep.items():
        e = cur.get(pid)
        if not e: stale += 1; continue
        c = inputs.setdefault(pid, card_input(e))
        if r.get("sourceHash") != source_hash(c): stale += 1; continue
        pr = problems(r)
        if pr: schema.append((pid, pr)); continue
        g = grounded(r, c)
        if g < 0.5: low.append((pid, round(g, 2)))
        good[pid] = ln
    total = len(cur) if IDS is None else len(IDS)
    todo = total - len(good)
    print(f"[{tag}] unique={len(keep)} dup_lines={dupes} unparsable={bad_parse} stale/unknown={stale} schema_bad={len(schema)} "
          f"low_grounding={len(low)} -> valid={len(good)} of {total} (remaining {todo})" + (f" [scope: {len(IDS)} ids]" if IDS is not None else ""))
    for pid, pr in schema[:5]: print("   schema:", pid, pr)
    for pid, g in low[:5]: print("   ungrounded:", pid, g)
    if PRUNE:
        shutil.copy(path, path + ".bak")
        write_text(path, "".join(l + "\n" for l in other + list(good.values())))
        print(f"   pruned -> {len(good)} lines in scope, {len(other)} outside scope kept (backup {path}.bak)")
