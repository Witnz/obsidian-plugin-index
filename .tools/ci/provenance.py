"""Provenance helpers shared by the CI builder (build_inventory.py) and the server-side ingest (copied next to dataset.py at deploy
time). Stdlib only, no I/O. Source preservation (what files/chunks exist) is kept apart from embedding eligibility (which
chunks were embedded): an inventory lists every chunk with `keep`/`reason`; only kept chunks exist in the `chunks` table."""
import bisect, collections, re

INVENTORY_VERSION = 1
# limits of the fetch/chunk pipeline; surfaced so "not found" can be told apart from "never fetched"
LIMITS = {"max_files_per_source": 300, "max_file_bytes": 1_000_000, "read_chars": 400_000}

_EXT = re.compile(r"\.(md|mdx|markdown|txt|rst)$", re.I)
_TOK = re.compile(r"[-_ .]+")
_DEV = {"development", "developer", "developers", "contributing", "contribute", "contributors", "architecture", "internals",
        "maintainers", "maintainer", "roadmap", "adr", "adrs", "rfc", "rfcs", "devguide"}
_META = {"license", "licence", "copying", "security", "funding", "sponsors", "authors", "credits", "notice", "conduct"}
_REL_ONE = {"changelog", "changes", "history", "whatsnew", "news", "releases"}


def doc_class(path, source=None):
    """'user' | 'developer' | 'release' | 'meta' from the path alone (deterministic, no content sniffing)."""
    segs = [s for s in path.replace("\\", "/").split("/") if s]
    cls = "user"
    for s in segs:
        toks = [t for t in _TOK.split(_EXT.sub("", s.lower())) if t]
        if not toks:
            continue
        rel = (toks[0] in _REL_ONE or "changelog" in toks or ("release" in toks and ("notes" in toks or "note" in toks))
               or (toks == ["release"] or toks == ["releases"]))
        if rel:
            return "release"
        if "release" in toks and any(t in toks for t in ("process", "checklist", "workflow", "howto")):
            cls = "developer"
        if any(t in _DEV for t in toks) or ("code" in toks and "conduct" in toks):
            cls = "developer" if "conduct" not in toks else "meta"
        if any(t in _META for t in toks):
            return "meta"
    return cls


def norm_alias(s):
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def aliases(entry, plugin_id):
    """(kind, alias) pairs for one plugin: id, name, owner/repo, repo name. Callers de-duplicate by (kind, alias_norm)."""
    out = [("id", plugin_id)]
    if entry.get("name"):
        out.append(("name", entry["name"]))
    repo = entry.get("canonical") or entry.get("repo")
    for r in {entry.get("repo"), entry.get("canonical")} - {None, ""}:
        out.append(("repo", r))
        if "/" in r:
            out.append(("repo_name", r.split("/", 1)[1]))
    seen, res = set(), []
    for k, a in out:
        key = (k, norm_alias(a))
        if key[1] and key not in seen:
            seen.add(key); res.append((k, a))
    return res


# ---- line locator ---------------------------------------------------------------------------------------------------
_MD = re.compile(r"[\s\*_`>#|~\\]+")
_ATX = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
_FENCE = re.compile(r"^\s{0,3}(```|~~~)")


_LIST = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?")
_KEY = 60


def _n(s):
    """Markdown-insensitive key of one line: list markers and emphasis removed, lower-cased, first 60 characters."""
    return _MD.sub(" ", _LIST.sub("", s)).strip().lower()[:_KEY]


def locate_lines(raw_text, chunks, min_line=8, min_cover=0.8):
    """Map each chunk (dict with 'heading' list and 'text') back to 1-based line numbers of the raw file.

    Returns one dict per chunk: heading_line (or None) and, only when verified, line_start/line_end. Verified means both
    end lines of the chunk body are found in order in the raw file and >= min_cover of the body's non-trivial lines occur
    inside that range; flattened tables or rewritten HTML therefore stay unverified rather than getting a guessed range."""
    lines = raw_text.splitlines()
    norm = [_n(l) for l in lines]
    idx = collections.defaultdict(list)
    for i, s in enumerate(norm):
        if s:
            idx[s].append(i)
    heads, fence = [], False
    for i, l in enumerate(lines):
        if _FENCE.match(l):
            fence = not fence
        elif not fence:
            m = _ATX.match(l)
            if m:
                heads.append((i, _n(m.group(2))))
    out, cur_line, cur_head = [], 0, 0
    for ch in chunks:
        res = {"heading_line": None, "line_start": None, "line_end": None, "lines_verified": False}
        if ch["heading"]:
            tgt = _n(ch["heading"][-1])
            for j in range(cur_head, len(heads)):
                if heads[j][1] == tgt:
                    res["heading_line"] = heads[j][0] + 1
                    cur_head = j
                    break
        body = [x for x in (_n(t) for t in ch["text"].splitlines()) if len(x) >= min_line]
        if body:
            a = idx.get(body[0], [])
            k = bisect.bisect_left(a, cur_line)
            s = a[k] if k < len(a) else None
            e = None
            if s is not None:
                b = idx.get(body[-1], [])
                k2 = bisect.bisect_left(b, s)
                e = b[k2] if k2 < len(b) else None
            if s is not None and e is not None:
                window = set(norm[s:e + 1])
                if sum(1 for x in body if x in window) / len(body) >= min_cover:
                    res.update(line_start=s + 1, line_end=e + 1, lines_verified=True)
                    cur_line = e + 1
        out.append(res)
    return out
