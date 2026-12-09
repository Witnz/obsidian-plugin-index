"""Measure the daily churn of obsidianmd/obsidian-releases so a diff-only refresh can size MIN_CHANGES / MAX_PER_RUN.

Usage:
    python -I stats_diff.py CLONE_DIR [--days 30] [--verify 8] [--seed 7] [--window 2] [--json OUT.json]

CLONE_DIR is a treeless clone made with
    git clone --filter=blob:none --no-checkout https://github.com/obsidianmd/obsidian-releases CLONE_DIR
Blobs are fetched lazily by `git show`; the clone is only read (a lazy fetch writes into CLONE_DIR/.git, nothing else).

What it does
  1. Takes the last commit of each UTC day (last --days days, plus one baseline snapshot before the window) of
     community-plugin-stats.json, and the community-plugins.json that was current at that commit.
  2. For each consecutive pair prints: ids added / removed in the stats file, ids whose `updated` changed,
     ids whose `downloads` changed, ids added / removed in community-plugins.json, and `work` = the size of the
     union a diff-only refresh would have to (re)process = registry-added + stats-added + updated-changed.
  3. Prints min / median / p90 / max, the share of days at or above each candidate MIN_CHANGES, and the same
     numbers for --window-day windows (the pipeline runs every 2 days, so that is the run size that matters).
  4. --verify N: for N plugins whose `updated` changed in the window, compares it with the GitHub
     releases/latest published_at (needs `gh` logged in; the token is never printed).
Stdlib only; read-only.
"""
import argparse, datetime as dt, json, random, subprocess, sys

STATS = "community-plugin-stats.json"
REG = "community-plugins.json"


def git(clone, *args, check=True):
    r = subprocess.run(["git", "-C", clone, *args], capture_output=True)
    if check and r.returncode:
        sys.exit(f"git {' '.join(args)} failed: {r.stderr.decode('utf-8', 'replace').strip()}")
    return r.stdout


def snapshots(clone, days):
    """[(sha, iso)] oldest first: last commit per UTC day within the window, plus one baseline before it."""
    out = git(clone, "log", f"--since={days}.days", "--format=%H%x09%cI", "--", STATS).decode().split("\n")
    by_day = {}
    for line in out:  # newest first
        if not line.strip():
            continue
        sha, iso = line.split("\t")
        day = dt.datetime.fromisoformat(iso).astimezone(dt.timezone.utc).date()
        by_day.setdefault(day, (sha, iso))  # first seen = latest of that day
    snaps = [by_day[d] for d in sorted(by_day)]
    if not snaps:
        sys.exit("no commits touching the stats file in the window")
    base = git(clone, "log", "-n", "1", "--format=%H%x09%cI", snaps[0][0] + "^", "--", STATS, check=False).decode().strip()
    if base:
        snaps.insert(0, tuple(base.split("\t")))
    return snaps


_cache = {}


def blob(clone, sha, path):
    key = (sha, path)
    if key not in _cache:
        _cache[key] = json.loads(git(clone, "show", f"{sha}:{path}"))
    return _cache[key]


def registry_at(clone, sha):
    """community-plugins.json (as {id: repo}) at the last commit <= sha that touched it."""
    last = git(clone, "rev-list", "-n", "1", sha, "--", REG).decode().strip()
    return {p["id"]: p.get("repo") for p in blob(clone, last, REG)}


def stats_at(clone, sha):
    return {k: (v.get("updated"), v.get("downloads")) for k, v in blob(clone, sha, STATS).items() if isinstance(v, dict)}


def diff(a, b):
    """a, b = (stats, registry); returns dict of id sets."""
    (sa, ra), (sb, rb) = a, b
    upd = {k for k in sa.keys() & sb.keys() if sa[k][0] != sb[k][0]}
    dl = {k for k in sa.keys() & sb.keys() if sa[k][1] != sb[k][1]}
    d = {
        "s_add": set(sb) - set(sa), "s_rem": set(sa) - set(sb), "upd": upd, "dl": dl,
        "r_add": set(rb) - set(ra), "r_rem": set(ra) - set(rb),
    }
    d["work"] = d["r_add"] | d["s_add"] | upd
    return d


def pct(xs, p):
    xs = sorted(xs)
    if not xs:
        return 0
    k = (len(xs) - 1) * p / 100
    f = int(k)
    c = min(f + 1, len(xs) - 1)
    return xs[f] + (xs[c] - xs[f]) * (k - f)


def summary(label, xs):
    return f"{label:<12} min {min(xs):>5}  median {pct(xs, 50):>7.1f}  p90 {pct(xs, 90):>7.1f}  max {max(xs):>5}  mean {sum(xs)/len(xs):>7.1f}"


def gh_release(repo):
    r = subprocess.run(["gh", "api", f"repos/{repo}/releases/latest"], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode:
        return None, (r.stderr.strip().splitlines() or ["gh error"])[0]
    j = json.loads(r.stdout)
    return j, None


def parse_iso(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("clone")
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--verify", type=int, default=8)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--window", type=int, default=2, help="run cadence in days for the windowed distribution")
    ap.add_argument("--json", help="also write per-day numbers to this file")
    a = ap.parse_args()

    snaps = snapshots(a.clone, a.days)
    data = []
    for sha, iso in snaps:
        data.append((sha, iso, stats_at(a.clone, sha), registry_at(a.clone, sha)))
    print(f"{len(data)} snapshots {data[0][1]} .. {data[-1][1]}  (stats ids: {len(data[0][2])} -> {len(data[-1][2])}, registry ids: {len(data[0][3])} -> {len(data[-1][3])})\n")

    rows = []
    print(f"{'day (UTC)':<11} {'s+':>4} {'s-':>4} {'upd':>5} {'dl':>6} {'reg+':>5} {'reg-':>5} {'work':>5}")
    for i in range(1, len(data)):
        d = diff(data[i - 1][2:], data[i][2:])
        day = dt.datetime.fromisoformat(data[i][1]).astimezone(dt.timezone.utc).strftime("%Y-%m-%d")
        rows.append({"day": day, "sha": data[i][0], **{k: len(v) for k, v in d.items()}, "_ids": d})
        print(f"{day:<11} {len(d['s_add']):>4} {len(d['s_rem']):>4} {len(d['upd']):>5} {len(d['dl']):>6} {len(d['r_add']):>5} {len(d['r_rem']):>5} {len(d['work']):>5}")

    print()
    for key, label in (("s_add", "stats added"), ("s_rem", "stats removed"), ("upd", "updated chg"), ("dl", "downloads chg"),
                       ("r_add", "registry add"), ("r_rem", "registry rem"), ("work", "work (union)")):
        print(summary(label, [r[key] for r in rows]))

    works = [r["work"] for r in rows]
    print("\nshare of days with work >= N:  " + "  ".join(f"N={n}: {sum(w >= n for w in works)}/{len(works)}" for n in (1, 3, 5, 10, 20, 30)))

    # how the work splits by popularity (downloads rank at the latest snapshot; the queue is ordered by installs)
    last_stats = data[-1][2]
    rank = {k: n for n, k in enumerate(sorted(last_stats, key=lambda k: -(last_stats[k][1] or 0)), 1)}
    edges = (500, 2000, 5000)
    print("\nwork per day by downloads rank at latest snapshot (mean / max per day):")
    prev = 0
    for e in edges + (10**9,):
        xs = [sum(prev < rank.get(i, 10**9) <= e for i in r["_ids"]["work"]) for r in rows]
        print(f"  rank {prev + 1:>5}-{'end' if e == 10**9 else e:<5}  mean {sum(xs)/len(xs):6.1f}  max {max(xs):>4}")
        prev = e
    back = sum(1 for i in range(1, len(data)) for k in diff(data[i - 1][2:], data[i][2:])["upd"] if (data[i][2][k][0] or 0) < (data[i - 1][2][k][0] or 0))
    print(f"`updated` moved backwards {back} times over the window (of {sum(r['upd'] for r in rows)} changes)")

    # windowed (what one pipeline run would see if it diffed against the last snapshot it processed)
    w = a.window
    win = [len(diff(data[i - w][2:], data[i][2:])["work"]) for i in range(w, len(data))]
    if win:
        print(f"\n{w}-day windows (every day as an end point, {len(win)} windows):")
        print(summary("work", win))
        print("share with work >= N:  " + "  ".join(f"N={n}: {sum(x >= n for x in win)}/{len(win)}" for n in (1, 3, 5, 10, 20, 30, 50)))
        # simulated schedule: a run is attempted every `w` days; it fires only if the work since the last
        # processed snapshot (union diff) is >= MIN_CHANGES, otherwise the work carries over to the next attempt.
        for n in (5, 50, 300):
            last, fired, sizes = 0, 0, []
            attempts = list(range(w, len(data), w))
            for i in attempts:
                u = len(diff(data[last][2:], data[i][2:])["work"])
                if u >= n:
                    fired += 1; sizes.append(u); last = i
            print(f"  MIN_CHANGES={n:<3}: {fired}/{len(attempts)} scheduled runs fire, sizes {sizes}")

    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump([{k: v for k, v in r.items() if k != "_ids"} for r in rows], f, indent=1)

    # ---- what does `updated` mean?
    if a.verify > 0:
        cand = sorted({i for r in rows for i in r["_ids"]["upd"]})
        # use the latest snapshot's value and repo; only plugins that still exist in the registry and have a github repo
        reg_now, stats_now = data[-1][3], data[-1][2]
        cand = [i for i in cand if i in reg_now and reg_now[i] and i in stats_now]
        random.Random(a.seed).shuffle(cand)
        print(f"\nverify `updated` against GitHub releases/latest ({a.verify} of {len(cand)} plugins whose `updated` changed in the window):")
        print(f"{'id':<34} {'updated (UTC)':<20} {'published_at':<20} {'created_at':<20} {'upd-pub':>10}  note")
        done = 0
        for pid in cand:
            if done >= a.verify:
                break
            rel, err = gh_release(reg_now[pid])
            if err:
                print(f"{pid:<34} {'-':<20} {'-':<20} {'-':<20} {'-':>10}  {reg_now[pid]}: {err}")
                continue
            done += 1
            upd = dt.datetime.fromtimestamp(stats_now[pid][0] / 1000, dt.timezone.utc)
            pub, cre = parse_iso(rel["published_at"]), parse_iso(rel["created_at"])
            delta = (upd - pub).total_seconds()
            note = "ok (<=60s of published_at)" if abs(delta) <= 60 else ("ok (within 1h)" if abs(delta) <= 3600 else
                   ("newer release exists after snapshot" if pub > upd else ("updated is later than release" if delta > 0 else "")))
            if rel.get("prerelease") or rel.get("draft"):
                note += " [prerelease/draft]"
            print(f"{pid:<34} {upd:%Y-%m-%d %H:%M:%S}  {pub:%Y-%m-%d %H:%M:%S}  {cre:%Y-%m-%d %H:%M:%S}  {delta:>9.0f}s  {note}  ({rel['tag_name']})")


if __name__ == "__main__":
    main()
