"""Stage 5: generate a retrieval 'profile card' per plugin with the Mistral Vibe CLI (headless).

Runs Vibe itself (Mistral's own product) so usage should count against the Vibe allowance. Batches
several plugins per call, one turn, no tools. Output: data/profiles/<tag>.jsonl (one JSON per line).
Categories are NOT generated: they come from the community site.

  python profile.py --model mistral-large-4 --tag large --limit 10
"""
import argparse, hashlib, json, re, subprocess, tempfile, threading
from concurrent.futures import ThreadPoolExecutor
from common import *

PROFILES = os.path.join(DATA, "profiles")
README_CHARS = 6000
LEAN_CONFIG = """enable_connectors = false
enable_mcp = false
enable_subagents = false
include_project_context = false
enabled_skills = ["__none__"]
disabled_plugins = ["vibe-security"]
"""
SYSTEM = """You write compact, factual retrieval cards for Obsidian community plugins.
Rules: use only the supplied information; never invent features; no marketing language;
never call tools; output ONLY a JSON array with one object per plugin, no prose, no code fences."""

SCHEMA = """For every plugin return an object with exactly these keys:
{
 "id": string (copy exactly),
 "summary": string, 1-2 plain sentences saying what it is,
 "problem": string, one sentence: the user pain it solves,
 "features": array of at most 6 short strings (concrete capabilities),
 "use_cases": array of 2-4 strings phrased as a user would ask, e.g. "I want to sync notes to Git",
 "requirements": {"desktop_only": true|false|null, "needs_api_key": true|false, "external_service": string|null, "needs_other_plugins": array of strings},
 "readme_quality": "good"|"thin"|"empty"
}
If the README is thin, rely on the description and say so in readme_quality. Keep every string short."""


def clean_readme(t):
    t = re.sub(r"<!--.*?-->", "", t, flags=re.S)
    t = re.sub(r"\[!\[[^\]]*\]\([^)]*\)\]\([^)]*\)", "", t)          # badge links
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", t)                          # images
    t = re.sub(r"<img[^>]*>|<br\s*/?>|</?(p|div|a|picture|source|details|summary)[^>]*>", " ", t, flags=re.I)
    t = re.sub(r"https?://\S{60,}", "<url>", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()[:README_CHARS]


def readme_path(e):
    return os.path.join(plugin_dir(e["id"]), f"{safe_name(e['id'])} - README.md")


def vault_ready(sel, sample=300, need=0.8):
    """True when the READMEs of (a sample of) the selected plugins are on disk.

    card_input() hashes the README excerpt, so a missing README changes the sourceHash and the plugin
    looks 'never profiled'. On a clean CI runner that would queue the whole catalog; refuse instead."""
    s = sel[:sample]
    return bool(s) and sum(os.path.exists(readme_path(e)) for e in s) >= need * len(s)


def card_input(e):
    rp = readme_path(e)
    readme = clean_readme(open(rp, encoding="utf-8", errors="replace").read()) if os.path.exists(rp) else ""
    return {"id": e["id"], "name": e["name"], "description": e["description"], "site_categories": e.get("categories", []),
            "github_topics": e.get("topics", []), "readme_excerpt": readme}


def source_hash(c):
    return hashlib.sha1(json.dumps(c, sort_keys=True).encode()).hexdigest()[:12]


def known_hashes(profiles_dir, tags):
    """{plugin id: set of sourceHashes already carded by any model}. Regenerating a card whose input did not
    change would spend gateway calls on an identical answer (and the merge would discard it anyway)."""
    known = {}
    for tag in tags:
        p = os.path.join(profiles_dir, f"{tag}.jsonl")
        if not os.path.exists(p):
            continue
        for line in open(p, encoding="utf-8"):
            if not line.strip():
                continue
            r = json.loads(line)
            if r.get("sourceHash"):
                known.setdefault(r["id"], set()).add(r["sourceHash"])
    return known


def run_vibe(batch, model, work):
    prompt = SCHEMA + "\n\nPlugins (JSON):\n" + json.dumps(batch, ensure_ascii=False) + "\n\nReturn the JSON array now."
    pf, sf, od = (os.path.join(work, n) for n in ("prompt.txt", "system.txt", "out"))
    write_text(pf, prompt)
    write_text(sf, SYSTEM)
    write_text(os.path.join(work, ".vibe", "config.toml"), LEAN_CONFIG)  # project config: no connectors/skills/plugins
    cmd = ["vibe", "--trust", "--workdir", work, "--prompt-file", pf, "--system-prompt-file", sf, "--output", "text",
           "--max-turns", "1", "--max-tokens", "150000", "--time-limit", "300", "--model", model,
           "--thinking", "off", "--output-dir", od]
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    exp = load_json(os.path.join(od, "export.json"), {})
    usage = exp.get("usage") or {}
    out = p.stdout
    if not usage or p.returncode:
        print(f"  vibe rc={p.returncode} outcome={exp.get('outcome')} error={exp.get('error')} stderr={p.stderr.strip()[-300:]!r} stdout={out.strip()[:300]!r}")
    a, b = out.find("["), out.rfind("]")
    cards = json.loads(out[a : b + 1]) if a >= 0 and b > a else []
    return cards, usage, exp.get("outcome"), p.returncode


GATEWAY_FATAL = threading.Event()      # set on an auth failure so the other workers stop instead of hammering the edge
GATEWAY_DOWN = threading.Event()       # set after DOWN_AFTER failed calls in a row (quota used up, outage): stop asking, leave cards pending
DOWN_AFTER = 3
_down = {"fails": 0, "last": ""}
_down_lock = threading.Lock()


def _gateway_result(ok, err=""):
    """Circuit breaker bookkeeping: N consecutive failed gateway calls = the gateway is out of capacity for this run."""
    with _down_lock:
        if ok:
            _down["fails"] = 0
            return
        _down["fails"] += 1
        _down["last"] = err
        if _down["fails"] >= DOWN_AFTER:
            GATEWAY_DOWN.set()


def run_gateway(batch, model, work):
    """Same contract as run_vibe, over the model gateway. `model` is ignored: the gateway walks its own model chain.

    usage["model_id"] carries the model that actually answered (recorded on every card). A degraded gateway answer
    (extractive text) is an error here, never a card. Unparseable/truncated output is retried as two halves."""
    import gateway_client as G
    if GATEWAY_FATAL.is_set():
        return [], {}, "aborted: gateway auth failed earlier in this run", 1
    if GATEWAY_DOWN.is_set():
        return [], {}, "aborted: gateway out of capacity earlier in this run", 1
    prompt = SCHEMA + "\n\nPlugins (JSON):\n" + json.dumps(batch, ensure_ascii=False) + "\n\nReturn the JSON array now."
    try:
        r = G.complete([{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}])
    except G.AuthError as e:
        GATEWAY_FATAL.set()
        sys.exit(f"gateway auth failed: {e}")
    except G.GatewayError as e:
        print(f"  gateway: {e}"[:300])
        _gateway_result(False, str(e)[:200])
        return [], {}, f"gateway: {e}"[:200], 1
    _gateway_result(True)
    out = r["result"]
    a, b = out.find("["), out.rfind("]")
    try:
        cards = json.loads(out[a : b + 1]) if a >= 0 and b > a else []
    except ValueError:
        cards = []
    usage = {"model_id": r["id"], "provider": r["provider"]}
    if not cards and len(batch) > 1:
        h = len(batch) // 2
        c1, u1, _, rc1 = run_gateway(batch[:h], model, work)
        c2, u2, _, rc2 = run_gateway(batch[h:], model, work)
        return c1 + c2, u2 or u1 or usage, None, rc1 or rc2
    return cards, usage, "ok" if cards else "unparseable", 0 if cards else 1


def main():
    ap = argparse.ArgumentParser()
    add_common_args(ap)
    ap.add_argument("--backend", choices=["vibe", "gateway"], default="vibe",
                    help="vibe = Mistral Vibe CLI (local only); gateway = the model gateway (works in CI)")
    ap.add_argument("--model", default="mistral-large-4", help="vibe backend only")
    ap.add_argument("--tag", help="output file data/profiles/<tag>.jsonl (default: large for vibe, gw for gateway)")
    ap.add_argument("--batch", type=int, help="plugins per call (default 15 for vibe, 8 for gateway: its output cap is 4000 tokens)")
    ap.add_argument("--workers", type=int, help="parallel calls (default 4 for vibe, 2 for gateway: its cooldowns are shared)")
    ap.add_argument("--allow-bulk", action="store_true", help="skip the missing-vault guard (whole-catalog run without --ids)")
    ap.add_argument("--budget-minutes", type=float, default=0,
                    help="stop starting new batches after this long; the rest stays without a card (CI re-queues it) "
                         "instead of the job being killed by its timeout")
    args = ap.parse_args()
    deadline = time.time() + args.budget_minutes * 60 if args.budget_minutes else None
    gw = args.backend == "gateway"
    args.tag = args.tag or ("gw" if gw else "large")
    args.batch = args.batch or (8 if gw else 15)
    args.workers = args.workers or (2 if gw else 4)
    if gw and args.tag in ("large", "glm"):
        sys.exit("--tag large/glm belong to the Vibe models; use another tag (default gw) for gateway cards")
    runner = run_gateway if gw else run_vibe
    repos = [e for e in load_json(jpath("repos.json"), []) if e.get("exists") and not e.get("archived") and e.get("readmeName")]
    repos.sort(key=lambda e: -(e.get("installations") or 0))  # best-known plugins first
    sel = select(repos, args)
    if not (args.ids or args.limit) and not args.allow_bulk and not vault_ready(sel):
        sys.exit("refusing to profile the whole catalog: README files are missing from the vault, so every plugin would "
                 "look changed. Pass --ids (CI / diff runs) or --allow-bulk if a full run is really intended.")
    out_path = os.path.join(PROFILES, f"{args.tag}.jsonl")
    known = known_hashes(PROFILES, {args.tag, "large", "glm", "gw"})
    todo = []
    for e in sel:
        c = card_input(e)
        if source_hash(c) not in known.get(e["id"], ()):   # a valid card from ANY model for this exact input = nothing to do
            todo.append(c)
    print(f"{len(sel)} selected, {len(todo)} to profile with {'the gateway' if gw else args.model}")
    os.makedirs(PROFILES, exist_ok=True)
    batches = [todo[s : s + args.batch] for s in range(0, len(todo), args.batch)]
    lock = threading.Lock()
    tot = {"in": 0, "out": 0, "cards": 0, "done": 0}

    def work_batch(batch):
        if deadline and time.time() > deadline:
            with lock:
                tot["done"] += 1
                tot["skipped"] = tot.get("skipped", 0) + len(batch)
            return
        for attempt in range(3):  # retry transient failures / rate limits with backoff
            with tempfile.TemporaryDirectory(prefix="vibe-profile-") as work:
                try:
                    cards, usage, outcome, rc = runner(batch, args.model, work)
                except Exception as e:  # bad JSON etc.
                    cards, usage, outcome, rc = [], {}, f"exception {e!r}"[:200], -1
            by = {c.get("id"): c for c in cards if isinstance(c, dict)}
            if by or attempt == 2 or GATEWAY_DOWN.is_set():     # no point retrying (and sleeping) against an exhausted gateway
                break
            time.sleep(20 * (attempt + 1))
        miss = [b["id"] for b in batch if b["id"] not in by]
        now_ = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with lock:
            tot["in"] += usage.get("input_tokens", 0)
            tot["out"] += usage.get("output_tokens", 0)
            tot["cards"] += len(batch) - len(miss)
            tot["done"] += 1
            with open(out_path, "a", encoding="utf-8", newline="\n") as f:
                for b in batch:
                    if b["id"] in by:
                        f.write(json.dumps({**by[b["id"]], "id": b["id"], "sourceHash": source_hash(b),
                                            "model": usage.get("model_id") or args.model, "generatedAt": now_}, ensure_ascii=False) + "\n")
            with open(os.path.join(PROFILES, "usage.jsonl"), "a", encoding="utf-8") as f:
                f.write(json.dumps({"tag": args.tag, "model": usage.get("model_id") or args.model, "n": len(batch), "usage": usage, "outcome": outcome,
                                    "rc": rc, "missing": miss, "at": now_}) + "\n")
            print(f"  {tot['done']}/{len(batches)} batches, {tot['cards']} cards, in={tot['in']} out={tot['out']}"
                  + (f" | MISSING {len(miss)}: {miss[:3]}" if miss else ""), flush=True)

    with ThreadPoolExecutor(args.workers) as ex:
        list(ex.map(work_batch, batches))
    if tot.get("skipped"):
        print(f"time budget reached: {tot['skipped']} plugins left without a card for the next run")
    if gw:
        down = GATEWAY_DOWN.is_set()
        save_json(os.path.join(PROFILES, "gateway_status.json"),
                  {"unavailable": down, "reason": _down["last"] if down else "", "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
        if down:
            print(f"gateway unavailable (quota or outage): {_down['last']}. The cards stay pending and are retried next run; this does not count against the plugins.")
    print(f"done: {tot['cards']} cards, input {tot['in']} tokens, output {tot['out']} tokens")


if __name__ == "__main__":
    main()
