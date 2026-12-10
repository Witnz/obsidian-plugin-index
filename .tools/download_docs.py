"""Stage 3: materialise README (all repos), docs/ folder and wiki (repo-plus list) into plugins/<shard>/<id>/.

READMEs come from the cache written by validate_repos.py (no extra network). Docs use a sparse
shallow clone, the wiki a shallow clone of <repo>.wiki.git; both authenticate with `gh auth token`.
"""
import argparse, re, shutil, stat, subprocess
from concurrent.futures import ThreadPoolExecutor
from common import *

EXTS = {".md", ".mdx", ".markdown", ".txt", ".rst"}
MAX_FILE = 1_000_000
MAX_FILES = 300
TMP = os.path.join(DATA, "tmp")


def rmtree(p):
    def onerr(fn, path, _):
        os.chmod(path, stat.S_IWRITE)
        fn(path)
    if os.path.exists(p):
        shutil.rmtree(p, onerror=onerr)


def git(args, cwd=None):
    p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, env=git_env(), timeout=300)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.strip()[-300:])
    return p.stdout


def inside(path, root):
    r = os.path.realpath(root)
    p = os.path.realpath(path)
    return p == r or p.startswith(r.rstrip(os.sep) + os.sep)


def copy_text_tree(src, dst, root=None):
    """Copy allowed text files preserving structure; returns file count. Replaces dst.

    The tree comes from a third-party clone, so symbolic links are never followed or copied: on Linux a checked-out
    `docs/x.md -> /proc/self/environ` (or `../../.git/config`) would otherwise land in the published corpus.
    `root` is the clone root; src must really live inside it.
    """
    rmtree(dst)
    root = root or src
    if os.path.islink(src) or not inside(src, root):
        return 0
    n = 0
    for dp, dn, fn in os.walk(src):
        dn[:] = [d for d in dn if d != ".git" and not os.path.islink(os.path.join(dp, d))]
        for f in sorted(fn):
            if os.path.splitext(f)[1].lower() not in EXTS:
                continue
            sp = os.path.join(dp, f)
            if os.path.islink(sp) or not os.path.isfile(sp) or not inside(sp, root):
                continue
            if os.path.getsize(sp) > MAX_FILE or n >= MAX_FILES:
                continue
            rel = os.path.relpath(sp, src).split(os.sep)
            dp2 = os.path.join(dst, *[safe_name(x) for x in rel])
            os.makedirs(os.path.dirname(dp2), exist_ok=True)
            shutil.copyfile(sp, dp2)
            n += 1
    return n


COMMITS = {}      # (plugin id, "docs") -> commit sha that was fetched; recorded as state.fetched[id]["docs_commit"] (provenance)


def head_sha(repo_dir):
    """Commit sha of the fetched clone, or None (never fails the fetch)."""
    try:
        out = git(["rev-parse", "HEAD"], cwd=repo_dir)
        out = out if isinstance(out, str) else getattr(out, "stdout", "") or ""
        s = out.strip()
        return s if re.fullmatch(r"[0-9a-f]{40}", s) else None
    except Exception:
        return None


def fetch_docs(e):
    tmp = os.path.join(TMP, safe_name(e["id"]) + "-docs")
    rmtree(tmp)
    try:
        git(["clone", "--depth", "1", "--filter=blob:none", "--sparse", e["url"] + ".git", tmp])
        git(["sparse-checkout", "set", e["docsDir"]], cwd=tmp)
        n = copy_text_tree(os.path.join(tmp, e["docsDir"]), os.path.join(plugin_dir(e["id"]), "docs"), root=tmp)
        COMMITS[(e["id"], "docs")] = head_sha(tmp)
        return e["id"], "docs", n, None
    except Exception as ex:
        return e["id"], "docs", 0, str(ex)
    finally:
        rmtree(tmp)


def fetch_wiki(e):
    tmp = os.path.join(TMP, safe_name(e["id"]) + "-wiki")
    rmtree(tmp)
    try:
        git(["clone", "--depth", "1", e["url"] + ".wiki.git", tmp])
        n = copy_text_tree(tmp, os.path.join(plugin_dir(e["id"]), "wiki"), root=tmp)
        return e["id"], "wiki", n, None
    except Exception as ex:
        return e["id"], "wiki", 0, str(ex)
    finally:
        rmtree(tmp)


def main():
    ap = argparse.ArgumentParser()
    add_common_args(ap)
    ap.add_argument("--only", choices=["readme", "docs", "wiki"], help="run one part only")
    ap.add_argument("--force", action="store_true",
                    help="fetch docs/wiki even when state.json says they are current (CI: the restored state does not "
                         "mean the files are on this machine's disk)")
    args = ap.parse_args()
    repos = {e["id"]: e for e in load_json(jpath("repos.json"), [])}
    fetch_list = select(load_json(jpath("repo-fetch-list.json"), []), args)
    plus_list = select(load_json(jpath("repo-plus-fetch-list.json"), []), args)
    state = load_json(jpath("state.json"), {})
    done = state.setdefault("fetched", {})

    # README: move from cache into the vault
    if args.only in (None, "readme"):
        n = 0
        for f in fetch_list:
            src = os.path.join(CACHE, "readme", safe_name(f["id"]) + ".md")
            if os.path.exists(src):
                dst = os.path.join(plugin_dir(f["id"]), f"{safe_name(f['id'])} - README.md")
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                os.replace(src, dst)
                n += 1
        print(f"readmes written: {n}")

    jobs = []
    for f in plus_list:
        r, st = repos[f["id"]], done.setdefault(f["id"], {})
        if args.only in (None, "docs") and f["docsDir"] and (args.force or st.get("docs") != r["pushedAt"]):
            jobs.append((fetch_docs, f))
        if args.only in (None, "wiki") and f["hasWiki"] and (args.force or st.get("wiki") != r.get("wikiSha")):
            jobs.append((fetch_wiki, f))
    print(f"docs/wiki jobs: {len(jobs)}")
    errs = 0
    with ThreadPoolExecutor(16) as ex:
        for i, (pid, kind, n, err) in enumerate(ex.map(lambda j: j[0](j[1]), jobs), 1):
            if err:
                errs += 1
                print(f"  FAIL {pid} {kind}: {err}")
                done[pid].pop(kind, None)         # not current any more: a restored marker must not hide the failure
                if kind == "docs":
                    done[pid].pop("docs_commit", None)
            else:
                done[pid][kind] = repos[pid]["pushedAt"] if kind == "docs" else repos[pid].get("wikiSha")
                if kind == "docs" and COMMITS.get((pid, "docs")):
                    done[pid]["docs_commit"] = COMMITS[(pid, "docs")]
            if i % 50 == 0 or i == len(jobs):
                print(f"  {i}/{len(jobs)}", flush=True)
                save_json(jpath("state.json"), state)
    save_json(jpath("state.json"), state)
    rmtree(TMP)
    print(f"done, {errs} failures")


if __name__ == "__main__":
    main()
