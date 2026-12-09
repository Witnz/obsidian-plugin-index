"""Run the whole pipeline: registry -> stats -> site -> validate -> download -> AI cards -> merge -> notes.

  python run_all.py [--limit N | --ids a,b] [--no-ai]

Extra args go to every stage that accepts them. --no-ai skips the Vibe stages (profile, key mode).
The AI stages are incremental: profile.py skips plugins whose source hash is unchanged, and
resolve_api_key_mode.py only classifies plugins it has not seen. They use the Vibe allowance, so a
failure there warns and continues instead of stopping the run.
"""
import subprocess, sys, os

here = os.path.dirname(os.path.abspath(__file__))
args = sys.argv[1:]
no_ai = "--no-ai" in args
extra = [a for a in args if a != "--no-ai"]
py = lambda name, *a: [sys.executable, os.path.join(here, name), *a]


def run(cmds, warn_only=False):
    """Run commands concurrently; return the names that failed."""
    procs = [(c[1], subprocess.Popen(c)) for c in cmds]
    failed = [os.path.basename(n) for n, p in procs if p.wait()]
    for f in failed:
        msg = f"{f} failed"
        if not warn_only:
            sys.exit(msg)
        print(f"WARNING: {msg}; continuing", file=sys.stderr)
    return failed


STAGES = [
    ("fetch_registry.py", [py("fetch_registry.py")], False),
    ("fetch_stats.py", [py("fetch_stats.py")], False),
    ("fetch_site.py", [py("fetch_site.py")], True),  # optional, undocumented API: keep going with stale site data
    ("validate_repos.py", [py("validate_repos.py", *extra)], False),
    ("download_docs.py", [py("download_docs.py", *extra)], False),
]
AI = [
    ("profile cards (Large + GLM, parallel)", [
        py("profile.py", "--model", "mistral-large-4", "--tag", "large", "--batch", "15", "--workers", "6", *extra),
        py("profile.py", "--model", "zai-glm-5-3-flash-vibe-free", "--tag", "glm", "--batch", "15", "--workers", "6", *extra)], True),
    ("verify_profiles.py --prune", [py("verify_profiles.py", "large", "glm", "--prune")], True),
    # prune can drop bad cards: fill them back in once, then re-verify
    ("profile cards (retry pruned)", [
        py("profile.py", "--model", "mistral-large-4", "--tag", "large", "--batch", "15", "--workers", "2", *extra),
        py("profile.py", "--model", "zai-glm-5-3-flash-vibe-free", "--tag", "glm", "--batch", "15", "--workers", "2", *extra)], True),
    ("resolve_api_key_mode.py", [py("resolve_api_key_mode.py")], True),
]
TAIL = [
    ("merge_profiles.py", [py("merge_profiles.py", "large", "glm")], True),
    ("build_notes.py", [py("build_notes.py", *extra)], False),
]

for name, cmds, warn in STAGES + ([] if no_ai else AI) + TAIL:
    print(f"\n== {name}", flush=True)
    run(cmds, warn_only=warn)
