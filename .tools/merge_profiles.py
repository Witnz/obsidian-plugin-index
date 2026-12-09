"""Merge two profile sets into data/profiles/merged.jsonl.

Large (primary) supplies summary/problem/features/requirements/readme_quality (more consistent).
Secondary (GLM) adds use_cases not already covered (token-overlap dedupe), capped at 5.
Disagreements on requirements are flagged in `review` for later checking.

  python merge_profiles.py [tag ...]        default: large glm     (CI: large glm gw)

Tags are in priority order: the first card a plugin has is the primary, the second one the secondary. A card
generated from an older source than the plugin's newest card (README/description changed since: different
sourceHash) is stale and ignored, so a fresh gateway card beats an outdated Large card.
"""
import re, sys
from common import *

TAGS = sys.argv[1:] or ["large", "glm"]
STOP = set("i want to a an the my of in and for with on it that is be can".split())


def load(tag):
    path = os.path.join(DATA, "profiles", f"{tag}.jsonl")
    out = {}
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            r = json.loads(line)
            out[r["id"]] = r  # later lines win
    return out


def toks(s):
    return {w for w in re.findall(r"[a-z0-9]+", s.lower()) if w not in STOP}


def dup(a, b):
    ta, tb = toks(a), toks(b)
    return bool(ta and tb) and len(ta & tb) / min(len(ta), len(tb)) >= 0.6


def current(have):
    """Keep only cards made from the newest source version of the plugin."""
    h = max(have, key=lambda tr: tr[1].get("generatedAt") or "")[1].get("sourceHash")
    return [(t, r) for t, r in have if r.get("sourceHash") in (h, None)] if h else have


def main():
    sets = [load(t) for t in TAGS]
    manifest = {e["id"]: e.get("isDesktopOnly") for e in load_json(jpath("repos.json"), []) if e.get("isDesktopOnly") is not None}
    overrides = load_json(os.path.join(DATA, "profiles", "api_key_overrides.json"), {})
    keymodes = load_json(os.path.join(DATA, "profiles", "api_key_mode.json"), {})
    out, n_both, n_review = [], 0, 0
    for pid in sorted(set().union(*sets)):
        have = current([(t, s[pid]) for t, s in zip(TAGS, sets) if pid in s])
        (P, a), (S, b) = have[0], (have[1] if len(have) > 1 else (None, None))
        base = dict(a)
        base["models"] = [t for t, _ in have]
        review = []
        if a and b:
            n_both += 1
            uc = list(a.get("use_cases", []))
            for u in b.get("use_cases", []):
                if len(uc) < 5 and not any(dup(u, x) for x in uc):
                    uc.append(u)
            base["use_cases"] = uc
            ra, rb = a.get("requirements") or {}, b.get("requirements") or {}
            if ra.get("needs_api_key") != rb.get("needs_api_key"):
                review.append(f"needs_api_key: {P}={ra.get('needs_api_key')} {S}={rb.get('needs_api_key')}")
            if a.get("readme_quality") != b.get("readme_quality"):
                review.append(f"readme_quality: {P}={a.get('readme_quality')} {S}={b.get('readme_quality')}")
        # desktop_only is authoritative in manifest.json (isDesktopOnly): override whatever the models guessed
        man = manifest.get(pid)
        if man is not None:
            base["requirements"] = {**(base.get("requirements") or {}), "desktop_only": bool(man)}
        o = overrides.get(pid)  # tie-break for model disagreements (resolve_api_key*.py)
        if o and any(x.startswith("needs_api_key") for x in review):
            review = [x for x in review if not x.startswith("needs_api_key")]
            base["requirements"] = {**(base.get("requirements") or {}), "needs_api_key": o["value"]}
            base["api_key_resolution"] = o["reason"]
        km = keymodes.get(pid)  # tri-state (required|optional|none) from resolve_api_key_mode.py; supersedes the boolean
        if km:
            base["requirements"] = {**(base.get("requirements") or {}), "needs_api_key": km["mode"] == "required", "api_key": km["mode"]}
            base["api_key_resolution"] = km["reason"]
            review = [x for x in review if not x.startswith("needs_api_key")]
        base["review"] = review
        n_review += bool(review)
        base.pop("sourceHash", None)
        out.append(base)
    path = os.path.join(DATA, "profiles", "merged.jsonl")
    write_text(path, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in out))
    print(f"merged {len(out)} ({n_both} from both models, {n_review} flagged for review) -> {path}")


if __name__ == "__main__":
    main()
