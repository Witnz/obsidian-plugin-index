"""On-disk format of the published dataset (shared by build_dataset.py and the server-side ingest). Standard library only.

branch `corpus`   plugins/<shard>/<id>.jsonl.gz   line 1 = meta, then one line per KEPT chunk (canonical JSON)
                  index.json                      {"schema_version", "seq", "plugins": {id: {"sha", "n", "bytes"}}}
branch `data`     snapshot of the pipeline state and the served cards, plus
                  manifest.json                   {"schema_version", "seq", "generatedAt", "counts", "delisted", "files": {...}}

`sha` is the SHA-256 of the *uncompressed* canonical JSONL, so a plugin whose text did not change keeps the same
hash (and the same file bytes: unchanged files are never rewritten) whatever zlib version produced the gzip.
`seq` is shared by both trees: a consumer only ingests when index.seq == manifest.seq.
"""
import gzip, hashlib, json, os, re

SCHEMA_VERSION = 1
CHUNK_KEYS = ("n", "src", "path", "heading", "kind", "code_only", "text", "hash")


def dumps(o):
    return json.dumps(o, ensure_ascii=False, separators=(",", ":"))


def sha256(b):
    return hashlib.sha256(b).hexdigest()


def plugin_path(pid):
    if not re.fullmatch(r"[A-Za-z0-9._-]+", pid):
        raise ValueError(f"unsafe plugin id {pid!r}")
    return f"plugins/{pid[0].lower() if pid[0].isalnum() else '_'}/{pid}.jsonl.gz"


def pack(meta, chunks):
    """Canonical uncompressed bytes of one plugin file."""
    lines = [dumps({"v": SCHEMA_VERSION, **meta})] + [dumps({k: c[k] for k in CHUNK_KEYS}) for c in chunks]
    return ("\n".join(lines) + "\n").encode("utf-8")


def gz(raw):
    return gzip.compress(raw, 9, mtime=0)


def read_plugin_bytes(path):
    with open(path, "rb") as f:
        return gzip.decompress(f.read())


def parse_plugin(raw):
    rows = [json.loads(l) for l in raw.decode("utf-8").split("\n") if l]
    return rows[0], rows[1:]


def load_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def verify(corpus_dir, data_dir, full=True):
    """Return a list of problems (empty = consistent). full=False checks structure only, not every file hash."""
    bad = []
    idx = load_json(os.path.join(corpus_dir, "index.json"))
    man = load_json(os.path.join(data_dir, "manifest.json"))
    if idx is None or man is None:
        return ["index.json or manifest.json missing"]
    for name, d in (("index", idx), ("manifest", man)):
        if d.get("schema_version") != SCHEMA_VERSION:
            bad.append(f"{name} schema_version {d.get('schema_version')} != {SCHEMA_VERSION}")
    if idx.get("seq") != man.get("seq"):
        bad.append(f"seq mismatch: corpus {idx.get('seq')} vs data {man.get('seq')} (publish in progress?)")
    for rel, f in (man.get("files") or {}).items():
        p = os.path.join(data_dir, *rel.split("/"))
        if not os.path.exists(p):
            bad.append(f"data file missing: {rel}")
        elif full and sha256(open(p, "rb").read()) != f["sha256"]:
            bad.append(f"data file hash mismatch: {rel}")
    on_disk = set()
    for d, _, fs in os.walk(os.path.join(corpus_dir, "plugins")):
        on_disk |= {f[: -len(".jsonl.gz")] for f in fs if f.endswith(".jsonl.gz")}
    listed = set(idx.get("plugins") or {})
    if on_disk != listed:
        bad.append(f"index vs files: {len(listed - on_disk)} listed but missing, {len(on_disk - listed)} on disk but unlisted")
    if full:
        for pid, e in (idx.get("plugins") or {}).items():
            p = os.path.join(corpus_dir, *plugin_path(pid).split("/"))
            if not os.path.exists(p):
                continue
            try:
                raw = read_plugin_bytes(p)
                meta, chunks = parse_plugin(raw)
            except Exception as ex:
                bad.append(f"{pid}: unreadable ({type(ex).__name__})")
                continue
            if sha256(raw) != e["sha"] or len(chunks) != e["n"] or meta.get("id") != pid:
                bad.append(f"{pid}: hash/count/id mismatch")
    return bad
