"""CI orchestrator (replaces run_all.py in GitHub Actions): plan -> validate -> docs -> hygiene [-> cards -> dataset].

Diff-only by construction: every stage gets `--ids <batch>` from the plan; nothing here touches the whole catalog.
`run_all.py` must NOT be used in CI (it writes the Obsidian vault via build_notes.py and runs the AI stages unbounded).

This script mutates DATA (promotes the new registry/stats snapshot, updates repos.json/state.json) and the vault
folder. On a runner both are scratch space restored from the `data` branch; the publish step is what persists them.
Locally, point PLUGINS_DATA / PLUGINS_VAULT at scratch copies before running it for real.

  python refresh.py [--plan plan.json] [--ids a,b] [--force] [--allow-large] [--dry-run]
Exit codes: 0 done or nothing to do, 2 a guard tripped (state missing, plan guard), other = a stage failed.
"""
import argparse, shutil, sys, os
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from common import *

HERE = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.abspath(os.path.join(HERE, ".."))
REQUIRED_STATE = ("registry.json", "stats.json", "repos.json", "state.json", "boilerplate.json")
CARD_STATE = ("profiles/large.jsonl", "profiles/glm.jsonl", "profiles/merged.jsonl")   # merge rewrites merged.jsonl from these
CARD_TAGS = ("large", "glm", "gw")                                                      # merge priority order


def py(script, *a):
    return [sys.executable, os.path.join(TOOLS, script), *a]


GATEWAY_ENV = ("CF_ACCESS_CLIENT_ID", "CF_ACCESS_CLIENT_SECRET", "GATEWAY_TOKEN", "GATEWAY_URL")
GITHUB_ENV = ("GH_TOKEN", "GITHUB_TOKEN")
SECRET_ENV = GATEWAY_ENV + GITHUB_ENV + ("PERSONAL_PATTERN",)
MAX_ATTEMPTS = int(os.environ.get("MAX_ATTEMPTS") or 5)          # a plugin that stays incomplete this many runs is parked
CARD_BUDGET_MINUTES = float(os.environ.get("CARD_BUDGET_MINUTES") or 30)


def stage_env(allow=()):
    """Environment for one stage: secrets only where the stage needs them. Stages parse untrusted third-party text
    (READMEs, cloned docs); a bug or a symlink trick there must not find the gateway credentials in its environment."""
    return {k: v for k, v in os.environ.items() if k not in SECRET_ENV or k in allow}


def run(name, cmd, dry, warn=False, allow=()):
    shown = " ".join(c if len(c) < 120 else c[:100] + f"...({len(c)} chars)" for c in cmd[2:])
    print(f"\n== {name}\n   {os.path.basename(cmd[1])} {shown}", flush=True)
    if dry:
        return 0
    rc = subprocess.run(cmd, env=stage_env(allow)).returncode
    if rc and not warn:
        sys.exit(f"{name} failed (rc={rc})")
    if rc:
        print(f"WARNING: {name} failed (rc={rc}); continuing with stale data", file=sys.stderr)
    return rc


def guard(msg):
    print(f"GUARD: {msg}", file=sys.stderr)
    sys.exit(2)


def promote():
    """The staged registry/stats become the working snapshot (published together with the results)."""
    for n in ("registry.json", "stats.json"):
        src = os.path.join(DATA, "next", n)
        if not os.path.exists(src):
            guard(f"{src} missing: plan_delta did not stage the new snapshot")
        shutil.copyfile(src, jpath(n) + ".tmp")
        os.replace(jpath(n) + ".tmp", jpath(n))


def lines(path):
    return sum(1 for _ in open(path, encoding="utf-8")) if os.path.exists(path) else 0


def card_hashes(ids):
    """{plugin id: set of sourceHash values of its cards across all card files}, for the given ids only."""
    want, out = set(ids), {}
    for tag in CARD_TAGS:
        p = os.path.join(DATA, "profiles", f"{tag}.jsonl")
        if os.path.exists(p):
            for l in open(p, encoding="utf-8"):
                r = json.loads(l)
                if r["id"] in want:
                    out.setdefault(r["id"], set()).add(r.get("sourceHash"))
    return out


def incomplete(ids, cards=True):
    """Plugins whose content or card could not be completed this run: they go back into the queue."""
    import profile as P                      # resolves to .tools/profile.py (TOOLS is first on sys.path), not the stdlib module
    repos = {e["id"]: e for e in load_json(jpath("repos.json"), [])}
    done = load_json(jpath("state.json"), {}).get("fetched") or {}
    hashes = card_hashes(ids) if cards else {}
    bad = []
    for i in ids:
        e, st = repos.get(i), done.get(i) or {}
        if not e:
            bad.append(i)
        elif e.get("exists"):
            readme = os.path.join(plugin_dir(i), f"{safe_name(i)} - README.md")
            if ((e.get("readmeName") and not os.path.exists(readme))
                    or (e.get("docsDir") and st.get("docs") != e.get("pushedAt"))
                    or (e.get("hasWiki") and st.get("wiki") != e.get("wikiSha"))
                    or (cards and e.get("readmeName") and not e.get("archived")
                        and P.source_hash(P.card_input(e)) not in hashes.get(i, ()))):
                bad.append(i)
    return bad


def next_ci_state(ci, ids, bad, queued, now, max_attempts=None, no_penalty=()):
    """Queue bookkeeping after a run (pure). `ids` = this batch, `bad` = the part of it that could not be completed,
    `queued` = the plan's leftovers. A plugin incomplete `max_attempts` runs in a row is parked (not retried every day,
    shown in the run summary) until upstream changes it again or a manual dispatch names it.
    `no_penalty` = incomplete through no fault of the plugin (the gateway ran out of capacity): re-queued, attempt not counted."""
    max_attempts = max_attempts or MAX_ATTEMPTS
    attempts, queued, bad, no_penalty = dict(ci.get("attempts") or {}), set(queued), set(bad), set(no_penalty)
    old_parked = set(ci.get("parked") or [])
    reopened = old_parked & (set(ids) | queued)               # selected again by a new change or a dispatch: fresh start
    for i in reopened:
        attempts.pop(i, None)
    for i in ids:                                             # consecutive failures only
        if i in bad and i in no_penalty:
            continue                                          # keep the count as it was
        if i in bad:
            attempts[i] = attempts.get(i, 0) + 1
        else:
            attempts.pop(i, None)
    parked = (old_parked - reopened) | {i for i in bad - no_penalty if attempts[i] >= max_attempts}
    return {**ci, "last_published_at": now, "pending": sorted((queued | bad) - parked),
            "attempts": attempts, "parked": sorted(parked)}


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--plan", help="use this plan.json (from the workflow's plan job) instead of planning here")
    ap.add_argument("--ids", default="", help="explicit plugin ids (dispatch): bypasses thresholds")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--allow-large", action="store_true")
    ap.add_argument("--no-site", action="store_true", help="skip the community-site sweep (categories/installations)")
    ap.add_argument("--no-ai", action="store_true", help="skip card generation (profile cards, key mode, merge)")
    ap.add_argument("--dry-run", action="store_true", help="plan, then print the stages without running or changing anything")
    ap.add_argument("--delta-dir", default=os.path.join(DATA, "delta"))
    ap.add_argument("--corpus-dir", help="working tree of the `corpus` branch: build the dataset into it (needs --data-dir)")
    ap.add_argument("--data-dir", help="working tree of the `data` branch")
    a = ap.parse_args()
    if bool(a.corpus_dir) != bool(a.data_dir):
        sys.exit("--corpus-dir and --data-dir go together")

    need = REQUIRED_STATE if not a.ids else ("repos.json", "state.json", "boilerplate.json")   # explicit ids need no diff snapshot
    need = need + (() if a.no_ai else CARD_STATE)
    missing = [n for n in need if not os.path.exists(jpath(n))]
    if missing:
        guard(f"state files missing in {DATA}: {missing}. Restore the `data` branch first; refusing to start from nothing "
              f"(that would re-fetch and re-profile the whole catalog)")

    plan_path = a.plan or jpath("plan.json")
    if not a.plan:
        cmd = py("ci/plan_delta.py", "--out", plan_path, *(["--force"] if a.force else []),
                 *(["--allow-large"] if a.allow_large else []), *(["--ids", a.ids] if a.ids else []))
        print("== plan", flush=True)
        rc = subprocess.run(cmd, env=stage_env()).returncode  # planning only reads and stages next/: also runs in --dry-run
        if rc:
            sys.exit(rc)                                      # 2 = guard tripped: keep the code so the workflow shows it
    plan = load_json(plan_path)
    if not plan:
        guard(f"no plan at {plan_path}")
    ids = plan["ids"]
    print(f"\nplan: go={plan['go']} | {plan['reason']} | batch {len(ids)} | queued {len(plan['pending'])}")
    if not plan["go"] or not ids:
        print("nothing to do; snapshot not advanced")
        return

    if not a.dry_run:
        promote()
    csv = ",".join(ids)
    chunks_dir = os.path.join(a.delta_dir, "chunks")
    stages = [    # (name, command, warn-only, skip, env names this stage may see)
        ("site sweep (categories, installations)", py("fetch_site.py"), True, a.no_site, ()),
        ("validate repos (GraphQL, only the batch)", py("validate_repos.py", "--ci", "--ids", csv), False, False, GITHUB_ENV),
        ("download README / docs / wiki (only the batch)", py("download_docs.py", "--ids", csv, "--force"), False, False, GITHUB_ENV),
        ("hygiene + chunking (only the batch)", py("hygiene.py", "--root", PLUGINS, "--emit-plugins", chunks_dir, "--ids", csv,
                                                    "--boilerplate", jpath("boilerplate.json")), False, False, ()),
    ]
    cards = [
        ("profile cards via the gateway (only the batch)",
         py("profile.py", "--backend", "gateway", "--tag", "gw", "--ids", csv, "--budget-minutes", str(CARD_BUDGET_MINUTES)), GATEWAY_ENV),
        ("verify new cards (only the batch)", py("verify_profiles.py", "gw", "--prune", "--ids", csv), ()),
        ("API-key mode (only the batch)", py("resolve_api_key_mode.py", "--backend", "gateway", "--ids", csv), GATEWAY_ENV),
        ("merge cards (priority large > glm > gw; stale cards ignored)", py("merge_profiles.py", *CARD_TAGS), ()),
    ]
    merged_before = lines(jpath("profiles/merged.jsonl"))
    for name, cmd, warn, skip, allow in stages:
        if not skip:
            run(name, cmd, a.dry_run, warn, allow)
    # an auth failure exits non-zero and fails the run; a gateway outage / used-up quota only leaves cards missing (re-queued below)
    status_file = jpath("profiles/gateway_status.json")
    if not a.dry_run and os.path.exists(status_file):
        os.remove(status_file)                                # never act on a previous run's verdict
    for name, cmd, allow in ([] if a.no_ai else cards):
        run(name, cmd, a.dry_run, allow=allow)
    outage = bool((load_json(status_file, {}) or {}).get("unavailable")) and not a.dry_run
    build = a.corpus_dir and py("ci/build_dataset.py", "--corpus-dir", a.corpus_dir, "--data-dir", a.data_dir,
                                "--delta-dir", chunks_dir, "--ids", csv)
    if a.dry_run and build:
        run("assemble dataset (corpus + data trees)", build, True)

    if a.dry_run:
        print("\ndry run: nothing changed")
        return
    if not a.no_ai and lines(jpath("profiles/merged.jsonl")) < 0.98 * merged_before:
        guard(f"merged cards shrank from {merged_before} to {lines(jpath('profiles/merged.jsonl'))}: card state was not restored; not publishing")
    bad = incomplete(ids, cards=not a.no_ai)
    # content problems count against a plugin; a card missing only because the gateway was out of capacity does not
    card_only = set(bad) - set(incomplete(ids, cards=False)) if outage else set()
    state = load_json(jpath("state.json"), {})
    state["ci"] = next_ci_state(state.get("ci") or {}, ids, bad, plan["pending"], time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                no_penalty=card_only)
    parked_all = state["ci"]["parked"]
    save_json(jpath("state.json"), state)
    save_json(os.path.join(a.delta_dir, "result.json"), {
        "ids": ids, "incomplete": bad, "parked": parked_all, "pending": state["ci"]["pending"], "removed": plan.get("removed", []),
        "counts": plan.get("counts", {}), "reason": plan["reason"], "mode": plan.get("mode"),
        "gateway_unavailable": outage, "cards_deferred": len(card_only)})
    if outage:                                                # shows as an annotation on the run page; the run itself stays green
        print(f"::warning title=Model gateway unavailable::{len(card_only)} plugin(s) published without a card; "
              f"they are re-queued and not penalized")
    if build:                                                 # state.json (just updated) is part of the data tree
        run("assemble dataset (corpus + data trees)", build, False)
    print(f"\nrefresh done: {len(ids)} plugins processed, {len(bad)} incomplete (re-queued), "
          f"{len(state['ci']['pending'])} pending, {len(parked_all)} parked")


if __name__ == "__main__":
    main()
