"""Last check before anything is force-pushed. Exit 0 = safe to publish, 1 = abort (nothing leaves the runner).

  1. exact-value grep: none of the secret values in the environment may appear in ANY file of either tree
     (gzip members are decompressed first). Catches a leak through an error message, a card, a README quote.
  2. personal-string regex (env PERSONAL_PATTERN, required): must not match any file of the `data` tree. Not applied to the
     corpus: that is third-party text, where e.g. private-network addresses are legitimate content.
  3. dataset invariants (dataset.verify, full): hashes, counts, schema_version, seq, index vs files.
  4. size: no file near the host's hard limit, no tree beyond a sane total.
Messages never print a matched value, only the file and which check failed.

  python publish_gate.py --corpus-dir CORPUS --data-dir DATA
"""
import argparse, gzip, os, re, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dataset as D

GATEWAY_ENV = ("CF_ACCESS_CLIENT_ID", "CF_ACCESS_CLIENT_SECRET", "GATEWAY_TOKEN", "GATEWAY_URL")
SECRET_ENV = GATEWAY_ENV + ("GH_TOKEN", "GITHUB_TOKEN")
MIN_SECRET_LEN = 8
MAX_FILE = 50 * 1024 * 1024
MAX_TREE = 600 * 1024 * 1024


def files(root):
    for dp, dn, fn in os.walk(root):
        dn[:] = [d for d in dn if d != ".git"]
        for f in fn:
            yield os.path.join(dp, f)


def content(path):
    b = open(path, "rb").read()
    if path.endswith(".gz"):
        try:
            return gzip.decompress(b)
        except Exception:
            return b
    return b


def check(corpus, data, env=None, expect_gateway=True):
    """expect_gateway: the gateway credentials must be present (run the gate in the job that holds them), or the secret
    grep would search for nothing and pass. Pass False only for a run that never calls the gateway."""
    env = os.environ if env is None else env
    bad = []
    secrets = [(n, env[n].encode()) for n in SECRET_ENV if len(env.get(n, "")) >= MIN_SECRET_LEN]
    if expect_gateway:
        bad += [f"{n} is not set: the gate must run where the secrets are, or it checks for nothing"
                for n in GATEWAY_ENV if len(env.get(n, "")) < MIN_SECRET_LEN]
    pattern = env.get("PERSONAL_PATTERN", "")
    if not pattern:
        bad.append("PERSONAL_PATTERN is not set: a gate without a pattern proves nothing")
    rx = re.compile(pattern.encode(), re.I) if pattern else None
    for tree, name in ((corpus, "corpus"), (data, "data")):
        total = 0
        for p in files(tree):
            rel = f"{name}/{os.path.relpath(p, tree)}".replace(os.sep, "/")
            size = os.path.getsize(p)
            total += size
            if size > MAX_FILE:
                bad.append(f"{rel}: {size / 1e6:.0f} MB exceeds the {MAX_FILE // 2**20} MB per-file limit")
            raw = content(p)
            for n, v in secrets:
                if v in raw:
                    bad.append(f"{rel}: contains the value of {n}")
            if rx and name == "data" and rx.search(raw):
                bad.append(f"{rel}: matches the personal-string pattern")
        if total > MAX_TREE:
            bad.append(f"{name} tree is {total / 1e6:.0f} MB, over the {MAX_TREE // 2**20} MB limit")
    bad += D.verify(corpus, data, full=True)
    return bad


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--corpus-dir", required=True)
    ap.add_argument("--data-dir", required=True)
    ap.add_argument("--no-ai", action="store_true", help="this run never called the gateway: its credentials are not required")
    a = ap.parse_args()
    bad = check(a.corpus_dir, a.data_dir, expect_gateway=not a.no_ai)
    if bad:
        print(f"PUBLISH GATE FAILED ({len(bad)} problems):", file=sys.stderr)
        for b in bad[:30]:
            print("  - " + b, file=sys.stderr)
        sys.exit(1)
    print("publish gate: clean")


if __name__ == "__main__":
    main()
