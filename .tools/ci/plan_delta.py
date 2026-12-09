"""CI step 1: decide whether a refresh run is worth doing and which plugins it touches (diff-only).

Compares the freshly fetched registry (community-plugins.json) and stats (community-plugin-stats.json) with the
snapshot in data/ (registry.json, stats.json, written by the last *published* run) and writes a plan:

  added         ids new in the registry
  updated       ids whose stats `updated` (release time) changed
  meta_changed  ids whose registry repo/name/author/description changed
  pending       leftovers of earlier runs (bounded queue) and ids that failed last time
  removed       ids gone from the registry (marked delisted downstream, never deleted)

Guards (see plan.md): MIN_CHANGES, MIN_INTERVAL_HOURS, MAX_WAIT_DAYS, MAX_PER_RUN (bounded queue ordered by
installations), and a state-loss guard that fails loudly instead of queueing the whole catalog.

Nothing here advances the snapshot. The new registry/stats are staged in --next-dir; refresh.py promotes them only
after a successful publish.

  python plan_delta.py --out plan.json [--ids a,b] [--force] [--allow-large]
Exit codes: 0 plan written (go true or false), 2 guard tripped (state loss / upstream shrink / bad ids).
"""
import argparse, calendar, re, sys, os
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from common import *
import fetch_stats

ISO = "%Y-%m-%dT%H:%M:%SZ"
ID_RX = re.compile(r"^[A-Za-z0-9._-]+$")          # ids go into command lines and file names: allow nothing else


class Guard(Exception):
    """A safety guard tripped: fail the run loudly instead of doing a big or wrong run."""


def envnum(name, default, cast=int):
    v = os.environ.get(name, "").strip()
    return cast(v) if v else default


def parse_stats(src):
    return {k: {"downloads": v.get("downloads"), "updated": v.get("updated")} for k, v in src.items() if isinstance(v, dict)}


def meta(e):
    return (e.get("repo"), e.get("name"), e.get("author"), e.get("description"))


def compute_delta(old_reg, new_reg, old_stats, new_stats):
    old, new = {e["id"]: e for e in old_reg}, {e["id"]: e for e in new_reg}
    both = sorted(set(old) & set(new))
    return {
        "added": sorted(set(new) - set(old)),
        "removed": sorted(set(old) - set(new)),
        "updated": [i for i in both if (new_stats.get(i) or {}).get("updated")
                    and (new_stats.get(i) or {}).get("updated") != (old_stats.get(i) or {}).get("updated")],
        "meta_changed": [i for i in both if meta(old[i]) != meta(new[i])],
    }


def to_epoch(ts):
    return calendar.timegm(time.strptime(ts, ISO)) if ts else None


def popularity(i, site, stats):
    return (site.get(i) or {}).get("installations") or (stats.get(i) or {}).get("downloads") or 0


def plan(old_reg, new_reg, old_stats, new_stats, ci_state, cfg, site=None, ids=None, now=None):
    """Pure decision function (unit tested). Returns the plan dict; raises Guard on state loss / bad input."""
    now = now or time.time()
    site = site or {}
    new_ids = {e["id"] for e in new_reg}
    if len(new_ids) < 100:
        raise Guard(f"upstream registry has only {len(new_ids)} plugins; refusing to plan from a broken download")
    out = {"generatedAt": time.strftime(ISO, time.gmtime(now)), "catalog": len(new_ids), "force": bool(cfg["force"])}

    if ids:                                                   # explicit dispatch: exactly these ids, no thresholds
        bad = [i for i in ids if not ID_RX.match(i)]
        unknown = [i for i in ids if i not in new_ids]
        if bad or unknown:
            raise Guard(f"bad ids {bad[:5]} / not in registry {unknown[:5]}")
        # refresh.py advances the snapshot after this run, so every change OUTSIDE the batch (and the queued backlog)
        # must move into `pending`, or one manual dispatch would silently drop them.
        d = (compute_delta(old_reg, new_reg, old_stats, new_stats) if old_reg and old_stats
             else {"added": [], "updated": [], "meta_changed": [], "removed": []})
        queued = [i for i in ci_state.get("pending", []) if i in new_ids]
        rest = [i for i in dict.fromkeys(d["added"] + d["updated"] + d["meta_changed"] + queued) if i not in set(ids)]
        rest.sort(key=lambda i: -popularity(i, site, new_stats))
        return out | {"mode": "ids", "go": True, "reason": f"dispatch with {len(ids)} explicit ids", "ids": list(ids),
                      "pending": rest, **d, "counts": {"batch": len(ids), "queued": len(rest)}}

    if not old_reg or not old_stats:
        raise Guard("snapshot (registry.json / stats.json) is missing: state was lost; restore the data branch, "
                    "do not let CI treat the whole catalog as new")
    if len(new_ids) < 0.9 * len(old_reg):
        raise Guard(f"registry shrank from {len(old_reg)} to {len(new_ids)}; upstream problem, refusing")

    d = compute_delta(old_reg, new_reg, old_stats, new_stats)
    pending = [i for i in ci_state.get("pending", []) if i in new_ids]
    cand = list(dict.fromkeys(d["added"] + d["updated"] + d["meta_changed"] + pending))
    unsafe = [i for i in cand if not ID_RX.match(i)]          # ids become file names: never trust the upstream registry
    if unsafe:
        print(f"WARNING: skipping {len(unsafe)} registry ids with unsafe characters: {unsafe[:5]}", file=sys.stderr)
        cand = [i for i in cand if ID_RX.match(i)]
    if len(cand) > cfg["state_loss_frac"] * len(new_ids) and not cfg["allow_large"]:
        raise Guard(f"{len(cand)} candidates is more than {cfg['state_loss_frac']:.0%} of {len(new_ids)} plugins: that looks "
                    f"like lost state or a bug, not new releases (use --allow-large to override once)")

    last = to_epoch(ci_state.get("last_published_at"))
    hours = (now - last) / 3600 if last else float("inf")
    days = hours / 24
    if not cand:
        go, reason = False, "no changes"
    elif cfg["force"]:
        go, reason = True, "forced"
    elif hours < cfg["min_interval_hours"]:
        go, reason = False, f"last publish {hours:.0f} h ago (< {cfg['min_interval_hours']} h)"
    elif len(cand) >= cfg["min_changes"]:
        go, reason = True, f"{len(cand)} changed plugins (>= {cfg['min_changes']})"
    elif days >= cfg["max_wait_days"]:
        go, reason = True, f"{len(cand)} changed plugins, but last publish {days:.0f} days ago (>= {cfg['max_wait_days']})"
    else:
        go, reason = False, f"{len(cand)} changed plugins (< {cfg['min_changes']})"

    cand.sort(key=lambda i: -popularity(i, site, new_stats))
    batch, rest = (cand[: cfg["max_per_run"]], cand[cfg["max_per_run"]:]) if go else ([], cand)
    return out | {"mode": "diff", "go": go, "reason": reason, "ids": batch, "pending": rest, **d,
                  "counts": {"added": len(d["added"]), "updated": len(d["updated"]), "meta_changed": len(d["meta_changed"]),
                             "removed": len(d["removed"]), "pending_in": len(pending), "candidates": len(cand),
                             "batch": len(batch), "queued": len(rest)}}


def write_github_output(p):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:                                                  # booleans and numbers only: never registry text
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"go={'true' if p['go'] else 'false'}\ncount={len(p['ids'])}\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", default=jpath("plan.json"))
    ap.add_argument("--next-dir", default=os.path.join(DATA, "next"), help="where the fetched registry/stats are staged")
    ap.add_argument("--ids", default="", help="explicit comma-separated plugin ids (dispatch); bypasses thresholds")
    ap.add_argument("--force", action="store_true", help="bypass MIN_CHANGES / MIN_INTERVAL_HOURS")
    ap.add_argument("--allow-large", action="store_true", help="bypass the state-loss candidate-fraction guard (once)")
    ap.add_argument("--registry-file", help="read the new registry from this file instead of downloading (tests)")
    ap.add_argument("--stats-file", help="read the new stats from this file instead of downloading (tests)")
    ap.add_argument("--min-changes", type=int)
    ap.add_argument("--min-interval-hours", type=float)
    ap.add_argument("--max-per-run", type=int)
    ap.add_argument("--max-wait-days", type=float)
    a = ap.parse_args()
    cfg = {"force": a.force, "allow_large": a.allow_large,
           "min_changes": a.min_changes if a.min_changes is not None else envnum("MIN_CHANGES", 5),
           "min_interval_hours": a.min_interval_hours if a.min_interval_hours is not None else envnum("MIN_INTERVAL_HOURS", 48, float),
           "max_per_run": a.max_per_run if a.max_per_run is not None else envnum("MAX_PER_RUN", 400),
           "max_wait_days": a.max_wait_days if a.max_wait_days is not None else envnum("MAX_WAIT_DAYS", 14, float),
           "state_loss_frac": envnum("STATE_LOSS_FRAC", 0.15, float)}

    raw = open(a.registry_file, "rb").read() if a.registry_file else http(REGISTRY_URL)[2]
    new_reg = json.loads(raw)
    assert isinstance(new_reg, list) and all("id" in e and "repo" in e for e in new_reg), "unexpected registry shape"
    assert len({e["id"] for e in new_reg}) == len(new_reg), "duplicate plugin ids in registry"
    raw = open(a.stats_file, "rb").read() if a.stats_file else http(fetch_stats.URL)[2]
    new_stats = parse_stats(json.loads(raw))

    try:
        p = plan(load_json(jpath("registry.json"), []), new_reg, load_json(jpath("stats.json"), {}), new_stats,
                 (load_json(jpath("state.json"), {}).get("ci") or {}), cfg,
                 site=load_json(jpath("site.json"), {}), ids=[i for i in a.ids.split(",") if i])
    except Guard as g:
        print(f"GUARD: {g}", file=sys.stderr)
        sys.exit(2)

    save_json(os.path.join(a.next_dir, "registry.json"), new_reg)
    save_json(os.path.join(a.next_dir, "stats.json"), new_stats)
    save_json(a.out, p)
    write_github_output(p)
    c = p["counts"]
    print(f"{'GO' if p['go'] else 'SKIP'}: {p['reason']} | batch {len(p['ids'])} | {json.dumps(c)}")


if __name__ == "__main__":
    main()
