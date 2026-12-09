"""Stage 2: validate registry repos via batched, parallel GraphQL; probe wikis; write the lists.

Incremental: a plugin is revalidated only if it is new, its stats `updated` changed, or its last
validation is older than FULL_DAYS (rolling weekly sweep). `--full` forces everything.

Outputs (data/): repos.json, repo-fetch-list.json, repo-plus-fetch-list.json,
cached README text in data/cache/readme/<id>.md (moved into the vault by download_docs.py).
"""
import argparse, json, re, subprocess
from concurrent.futures import ThreadPoolExecutor
from common import *

BATCH = 40
WORKERS = 6          # parallel GraphQL requests
WIKI_WORKERS = 24    # parallel git ls-remote
DOC_DIRS = {"docs", "doc", "documentation"}
README_RX = re.compile(r"^readme(\.(md|markdown|mdown|mkd|txt|rst))?$", re.I)
REPO_RX = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
FULL_DAYS = 7
WIKI_RECHECK_DAYS = 7
ISO = "%Y-%m-%dT%H:%M:%SZ"

META = """nameWithOwner isArchived isFork isDisabled pushedAt stargazerCount hasWikiEnabled
  licenseInfo{spdxId}
  repositoryTopics(first:20){nodes{topic{name}}}
  root:object(expression:"HEAD:"){... on Tree{entries{name type}}}"""


def q(s):
    return json.dumps(s)


def now():
    return time.strftime(ISO, time.gmtime())


def age_days(ts):
    return (time.time() - time.mktime(time.strptime(ts, ISO))) / 86400 if ts else 1e9


def run_batch(repos, body):
    parts = []
    for i, r in enumerate(repos):
        o, n = r.split("/")
        parts.append(f"r{i}:repository(owner:{q(o)},name:{q(n)}){{{body(i)}}}")
    out = graphql("query{rateLimit{cost remaining} " + " ".join(parts) + "}")
    return [out["data"].get(f"r{i}") for i in range(len(repos))], out["data"]["rateLimit"]


def pick_readme(entries):
    cands = [e["name"] for e in entries if e["type"] == "blob" and README_RX.match(e["name"])]
    cands.sort(key=lambda n: (not n.lower().endswith(".md"), n))
    return cands[0] if cands else None


def base(e):
    return {k: e[k] for k in ("id", "name", "author", "description", "repo")} | {"url": f"https://github.com/{e['repo']}"}


def pmap(fn, items, workers, label):
    done = 0
    with ThreadPoolExecutor(workers) as ex:
        for res in ex.map(fn, items):
            done += 1
            if done % 10 == 0 or done == len(items):
                print(f"  {label} batch {done}/{len(items)}", flush=True)
            yield res


def phase_a(todo, repos, stats, site):
    valid = []
    for e in todo:
        if REPO_RX.match(e["repo"]):
            valid.append(e)
        else:
            repos[e["id"]] = {**base(e), "exists": False, "reason": "invalid repo string", "validatedAt": now()}
    chunks = [valid[s : s + BATCH] for s in range(0, len(valid), BATCH)]

    def fetch(chunk):
        return chunk, run_batch([e["repo"] for e in chunk], lambda i: META)[0]

    for chunk, res in pmap(fetch, chunks, WORKERS, "A"):
        for e, r in zip(chunk, res):
            prev = repos.get(e["id"], {})
            common_ = {**base(e), "validatedAt": now(), "statsUpdated": stats.get(e["id"], {}).get("updated"),
                       "siteRelease": site.get(e["id"], {}).get("latest_release_at")}
            if r is None:
                repos[e["id"]] = {**common_, "exists": False, "reason": "not found"}
                continue
            tree = (r.get("root") or {}).get("entries") or []
            docs = next((t["name"] for t in tree if t["type"] == "tree" and t["name"].lower() in DOC_DIRS), None)
            repos[e["id"]] = {
                **common_,
                "exists": True,
                "canonical": r["nameWithOwner"],
                "renamed": r["nameWithOwner"].lower() != e["repo"].lower(),
                "archived": r["isArchived"] or r["isDisabled"],
                "fork": r["isFork"],
                "pushedAt": r["pushedAt"],
                "stars": r["stargazerCount"],
                "license": (r["licenseInfo"] or {}).get("spdxId"),
                "topics": [n["topic"]["name"] for n in r["repositoryTopics"]["nodes"]],
                "hasWikiEnabled": r["hasWikiEnabled"],
                "readmeName": pick_readme(tree),
                "docsDir": docs,
                "hasDocs": docs is not None,
                **{k: prev[k] for k in ("contentPushedAt", "version", "minAppVersion", "isDesktopOnly",
                                        "hasWiki", "wikiSha", "wikiCheckedAt") if k in prev},
            }


def needs_content(e):
    sid = safe_name(e["id"])
    return e.get("exists") and (e.get("contentPushedAt") != e["pushedAt"] or (
        e["readmeName"] and not os.path.exists(os.path.join(CACHE, "readme", sid + ".md"))
        and not os.path.exists(os.path.join(plugin_dir(e["id"]), f"{sid} - README.md"))))


def phase_b(repos, ids):
    todo = [repos[i] for i in ids if needs_content(repos[i])]
    print(f"content fetch: {len(todo)} repos changed or new")
    chunks = [todo[s : s + 25] for s in range(0, len(todo), 25)]

    def fetch(chunk):
        def body(i):
            rn = chunk[i]["readmeName"]
            rd = f'readme:object(expression:{q("HEAD:" + rn)}){{... on Blob{{text}}}}' if rn else ""
            return f'manifest:object(expression:"HEAD:manifest.json"){{... on Blob{{text}}}} {rd}'
        return chunk, run_batch([e["canonical"] for e in chunk], body)[0]

    for chunk, res in pmap(fetch, chunks, WORKERS, "B"):
        for e, r in zip(chunk, res):
            if r is None:
                continue
            txt = (r.get("readme") or {}).get("text")
            if txt is not None:
                write_text(os.path.join(CACHE, "readme", safe_name(e["id"]) + ".md"), txt)
            try:
                m = json.loads((r.get("manifest") or {}).get("text") or "{}")
            except ValueError:
                m = {}
            e["version"], e["minAppVersion"], e["isDesktopOnly"] = m.get("version"), m.get("minAppVersion"), m.get("isDesktopOnly")
            e["contentPushedAt"] = e["pushedAt"]


def probe_wiki(e):
    url = f"https://github.com/{e['canonical']}.wiki.git"
    try:
        p = subprocess.run(["git", "ls-remote", url, "HEAD"], capture_output=True, text=True, env=git_env(), timeout=60)
    except subprocess.TimeoutExpired:
        return e["id"], None, None
    if p.returncode == 0 and p.stdout.strip():
        return e["id"], True, p.stdout.split()[0]
    if "not found" in p.stderr.lower() or p.returncode == 0:
        return e["id"], False, None
    return e["id"], None, None  # transient error: leave unchanged


def phase_wiki(repos, ids, force=False):
    due = []
    for i in ids:
        e = repos[i]
        if not (e.get("exists") and e.get("hasWikiEnabled")):
            e["hasWiki"], e["wikiSha"] = False, None
        elif force or age_days(e.get("wikiCheckedAt")) > WIKI_RECHECK_DAYS:
            due.append(e)
    print(f"wiki probe: {len(due)} repos")
    n = 0
    with ThreadPoolExecutor(WIKI_WORKERS) as ex:
        for i, ok, sha in ex.map(probe_wiki, due):
            n += 1
            if ok is not None:
                repos[i]["hasWiki"], repos[i]["wikiSha"], repos[i]["wikiCheckedAt"] = ok, sha, now()
            if n % 500 == 0:
                print(f"  wiki {n}/{len(due)}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    add_common_args(ap)
    ap.add_argument("--no-wiki", action="store_true")
    ap.add_argument("--full", action="store_true", help="revalidate everything")
    ap.add_argument("--ci", action="store_true",
                    help="diff-only mode: requires --ids; revalidates exactly those ids and probes their wikis; "
                         "no rolling FULL_DAYS sweep, no WIKI_RECHECK_DAYS sweep, no pruning")
    args = ap.parse_args()
    if args.ci and (not args.ids or args.full):
        sys.exit("--ci requires --ids and cannot be combined with --full (a CI run must never touch the whole catalog)")
    registry = load_json(jpath("registry.json"))
    if not registry:
        sys.exit("run fetch_registry.py first")
    stats = load_json(jpath("stats.json"), {})
    site = load_json(jpath("site.json"), {})
    sel = select(registry, args)
    repos = {e["id"]: e for e in load_json(jpath("repos.json"), [])}
    if not (args.ids or args.limit):
        keep = {e["id"] for e in registry}
        repos = {k: v for k, v in repos.items() if k in keep}

    def stale(e):
        p = repos.get(e["id"])
        return (args.ci or args.full or not p or not p.get("validatedAt") or age_days(p["validatedAt"]) > FULL_DAYS
                or (stats and stats.get(e["id"], {}).get("updated") != p.get("statsUpdated"))
                or (site and site.get(e["id"], {}).get("latest_release_at") != p.get("siteRelease")))

    todo = [e for e in sel if stale(e)]
    print(f"{len(sel)} in scope, {len(todo)} to revalidate")
    t0 = time.time()
    phase_a(todo, repos, stats, site)
    save_json(jpath("repos.json"), sorted(repos.values(), key=lambda e: e["id"]))  # checkpoint
    ids = [e["id"] for e in sel]
    phase_b(repos, [e["id"] for e in todo])
    if not args.no_wiki:
        phase_wiki(repos, ids, force=args.ci)
    for e in repos.values():
        e["hasDocsOrWiki"] = bool(e.get("hasDocs") or e.get("hasWiki"))
        st = site.get(e["id"])
        e["onSite"] = bool(st)
        if st:
            e["categories"] = st["tags"] or []
            e["rating"], e["health"], e["installations"] = st["rating"], st["health"], st["installations"]
            e["securityStatus"], e["official"], e["latestReleaseAt"] = st["security_status"], st["official"], st["latest_release_at"]
        s = stats.get(e["id"])
        if s:
            e["downloads"], e["releaseUpdated"] = s["downloads"], (
                time.strftime(ISO, time.gmtime(s["updated"] / 1000)) if s.get("updated") else None)
    out = sorted(repos.values(), key=lambda e: e["id"])
    save_json(jpath("repos.json"), out)
    ok = [e for e in out if e.get("exists")]
    save_json(jpath("repo-fetch-list.json"),
              [{"id": e["id"], "repo": e["canonical"], "url": f"https://github.com/{e['canonical']}"} for e in ok])
    plus = [{"id": e["id"], "repo": e["canonical"], "url": f"https://github.com/{e['canonical']}",
             "docsDir": e.get("docsDir"), "hasWiki": bool(e.get("hasWiki"))} for e in ok if e["hasDocsOrWiki"]]
    save_json(jpath("repo-plus-fetch-list.json"), plus)
    print(f"total {len(out)} | exist {len(ok)} | missing {len(out) - len(ok)} | docs {sum(1 for e in ok if e.get('hasDocs'))} | "
          f"wiki {sum(1 for e in ok if e.get('hasWiki'))} | plus {len(plus)} | renamed {sum(1 for e in ok if e.get('renamed'))} | "
          f"archived {sum(1 for e in ok if e.get('archived'))} | {time.time() - t0:.0f}s")


if __name__ == "__main__":
    main()
