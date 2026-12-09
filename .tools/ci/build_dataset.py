"""Assemble the two published trees from the pipeline state (layout and rules in dataset.py).

  seed   (local, once):  build_dataset.py --corpus-dir OUT/corpus --data-dir OUT/data --chunks chunks.jsonl --full
  update (CI):           build_dataset.py --corpus-dir CHECKOUT/corpus --data-dir CHECKOUT/data \\
                                          --delta-dir data/delta/chunks --ids a,b
Both directories are working trees of the two orphan branches and are updated in place. Only plugins in the chunk
source are touched; unchanged plugins keep their exact file bytes (git then uploads nothing for them). Plugins that lose
all text are removed from the corpus; plugins that left the registry are kept and listed in manifest.delisted.
Prints and (in Actions) outputs changed=true|false: nothing changed => nothing to publish, seq not bumped.
"""
import argparse, json, os, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dataset as D

TOOLS = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, TOOLS)
from common import DATA, jpath, safe_name

DATA_FILES = ("registry.json", "stats.json", "site.json", "repos.json", "state.json", "boilerplate.json",
              "profiles/large.jsonl", "profiles/glm.jsonl", "profiles/gw.jsonl", "profiles/merged.jsonl",
              "profiles/api_key_mode.json", "profiles/api_key_overrides.json")
REQUIRED = ("repos.json", "registry.json", "profiles/merged.jsonl")


def nested(a, b):
    """True when the two folders are the same or one contains the other (symlinks resolved)."""
    ra, rb = os.path.realpath(a), os.path.realpath(b)
    return ra == rb or ra.startswith(rb.rstrip(os.sep) + os.sep) or rb.startswith(ra.rstrip(os.sep) + os.sep)


def atomic_write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "wb") as f:
        f.write(data)
    os.replace(path + ".tmp", path)


def read_full(path):
    """Group a full `hygiene --emit` chunks.jsonl (sorted by plugin) into (plugin, records)."""
    cur, buf, seen = None, [], set()
    for line in open(path, encoding="utf-8"):
        r = json.loads(line)
        if r["plugin"] != cur:
            if cur is not None:
                yield cur, buf
            if r["plugin"] in seen:
                raise SystemExit(f"{path} is not grouped by plugin ({r['plugin']} reappears)")
            cur, buf = r["plugin"], []
            seen.add(cur)
        buf.append(r)
    if cur is not None:
        yield cur, buf


def read_delta(directory, ids):
    for pid in ids:
        p = os.path.join(directory, safe_name(pid) + ".chunks.jsonl")
        if not os.path.exists(p):
            raise SystemExit(f"no hygiene output for {pid} in {directory}")
        yield pid, [json.loads(l) for l in open(p, encoding="utf-8") if l.strip()]


def to_chunk(r):
    return {"n": r["n"], "src": r["source"], "path": r["path"], "heading": r["heading"], "kind": r["kind"],
            "code_only": r["code_only"], "text": r["text"], "hash": r["hash"]}


def meta_for(pid, e):
    """Attribution only (stable between runs: no push dates, so untouched text keeps its hash)."""
    canon = (e or {}).get("canonical") or (e or {}).get("repo")
    return {"id": pid, "repo": canon, "url": f"https://github.com/{canon}" if canon else None, "license": (e or {}).get("license")}


def load_excluded(path):
    """Takedown list: {"plugins": ["id", ...]}. Excluded plugins never enter (or stay in) the published corpus."""
    d = D.load_json(path, {}) if path else {}
    ids = d.get("plugins") if isinstance(d, dict) else None
    if ids is not None and not (isinstance(ids, list) and all(isinstance(i, str) for i in ids)):
        sys.exit(f"{path}: 'plugins' must be a list of plugin ids")
    return sorted(set(ids or []))


def update_corpus(corpus_dir, source, repos, prune_missing, excluded=()):
    idx = D.load_json(os.path.join(corpus_dir, "index.json")) or {"schema_version": D.SCHEMA_VERSION, "seq": 0, "plugins": {}}
    plugins, changed, seen = idx["plugins"], set(), set()
    excluded = set(excluded)

    def drop(pid):
        p = os.path.join(corpus_dir, *D.plugin_path(pid).split("/"))
        if os.path.exists(p):
            os.remove(p)
        plugins.pop(pid, None)
        changed.add(pid)

    for pid, recs in source:
        seen.add(pid)
        kept = [to_chunk(r) for r in recs if r["keep"]] if pid not in excluded else []
        if not kept:
            if pid in plugins:
                drop(pid)
            continue
        raw = D.pack(meta_for(pid, repos.get(pid)), kept)
        h = D.sha256(raw)
        path = os.path.join(corpus_dir, *D.plugin_path(pid).split("/"))
        if plugins.get(pid, {}).get("sha") == h and os.path.exists(path):
            continue
        blob = D.gz(raw)
        atomic_write(path, blob)
        plugins[pid] = {"sha": h, "n": len(kept), "bytes": len(blob)}
        changed.add(pid)
    if prune_missing:
        for pid in sorted(set(plugins) - seen):
            drop(pid)
    for pid in sorted(excluded & set(plugins)):               # a takedown also covers plugins this run did not touch
        drop(pid)
    return idx, changed


def update_data(data_dir, src_dir):
    """Copy the whitelisted state/card files; return ({rel: {sha256, bytes}}, changed?)."""
    files, changed = {}, False
    for rel in DATA_FILES:
        s = os.path.join(src_dir, *rel.split("/"))
        if not os.path.exists(s):
            if rel in REQUIRED:
                raise SystemExit(f"required file missing: {s}")
            continue
        b = open(s, "rb").read()
        files[rel] = {"sha256": D.sha256(b), "bytes": len(b)}
        d = os.path.join(data_dir, *rel.split("/"))
        if not os.path.exists(d) or open(d, "rb").read() != b:
            atomic_write(d, b)
            changed = True
    for dp, dn, fn in os.walk(data_dir):                     # drop anything that is no longer part of the snapshot
        dn[:] = [x for x in dn if x != ".git"]
        for f in fn:
            rel = os.path.relpath(os.path.join(dp, f), data_dir).replace(os.sep, "/")
            if rel not in files and rel != "manifest.json":
                os.remove(os.path.join(dp, f))
                changed = True
    return files, changed


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--corpus-dir", required=True)
    ap.add_argument("--data-dir", required=True)
    ap.add_argument("--data-src", default=DATA, help="pipeline data folder (default: the repo's data/)")
    ap.add_argument("--chunks", help="full hygiene --emit chunks.jsonl (seed)")
    ap.add_argument("--delta-dir", help="per-plugin hygiene output of this run (update); needs --ids")
    ap.add_argument("--ids", default="")
    ap.add_argument("--full", action="store_true", help="the chunk source is the whole catalog: drop plugins missing from it")
    ap.add_argument("--exclude", default=os.path.join(os.path.dirname(TOOLS), "exclude.json"),
                    help="takedown list (default: exclude.json at the repository root, if present)")
    a = ap.parse_args()
    if bool(a.chunks) == bool(a.delta_dir):
        sys.exit("give exactly one of --chunks / --delta-dir")
    if a.delta_dir and (not a.ids or a.full):
        sys.exit("--delta-dir needs --ids and cannot be combined with --full")
    for flag, d in (("--data-dir", a.data_dir), ("--corpus-dir", a.corpus_dir)):
        if nested(d, a.data_src):
            sys.exit(f"{flag} must not be, contain or sit inside the pipeline data folder: the build prunes every file "
                     f"it does not publish, which would delete state, caches and plans")
    if nested(a.data_dir, a.corpus_dir):
        sys.exit("--data-dir and --corpus-dir must be separate folders")
    os.makedirs(a.corpus_dir, exist_ok=True)
    os.makedirs(a.data_dir, exist_ok=True)

    repos = {e["id"]: e for e in D.load_json(os.path.join(a.data_src, "repos.json"), [])}
    registry = {e["id"] for e in D.load_json(os.path.join(a.data_src, "registry.json"), [])}
    source = read_full(a.chunks) if a.chunks else read_delta(a.delta_dir, [i for i in a.ids.split(",") if i])
    excluded = load_excluded(a.exclude)
    idx, changed_plugins = update_corpus(a.corpus_dir, source, repos, a.full, excluded)
    files, data_changed = update_data(a.data_dir, a.data_src)

    old = D.load_json(os.path.join(a.data_dir, "manifest.json")) or {}
    delisted = sorted(i for i, e in repos.items() if i not in registry or not e.get("exists"))
    core = {"files": files, "delisted": delisted, "excluded": excluded}
    changed = bool(changed_plugins) or data_changed or {k: old.get(k) for k in core} != core
    if changed:
        seq = max(idx.get("seq", 0), old.get("seq", 0)) + 1
        idx["seq"] = seq
        idx["schema_version"] = D.SCHEMA_VERSION
        cards = sum(1 for _ in open(os.path.join(a.data_src, "profiles", "merged.jsonl"), encoding="utf-8"))
        man = {"schema_version": D.SCHEMA_VERSION, "seq": seq, "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "counts": {"plugins": len(idx["plugins"]), "chunks": sum(p["n"] for p in idx["plugins"].values()),
                          "cards": cards, "delisted": len(delisted)}, **core}
        atomic_write(os.path.join(a.corpus_dir, "index.json"), (json.dumps(idx, separators=(",", ":")) + "\n").encode())
        atomic_write(os.path.join(a.data_dir, "manifest.json"), (json.dumps(man, indent=1) + "\n").encode())
        print(f"changed=true seq={seq} plugins_rewritten={len(changed_plugins)} {json.dumps(man['counts'])}")
    else:
        print("changed=false (nothing to publish; seq unchanged)")
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"changed={'true' if changed else 'false'}\n")
    problems = D.verify(a.corpus_dir, a.data_dir, full=False)
    if problems:
        sys.exit("dataset inconsistent: " + "; ".join(problems[:5]))


if __name__ == "__main__":
    main()
