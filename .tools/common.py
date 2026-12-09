"""Shared helpers for the plugin-registry pipeline (stdlib only)."""
import json, os, re, subprocess, sys, time, urllib.request, urllib.error

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DATA = os.environ.get("PLUGINS_DATA") or os.path.join(ROOT, "data")        # env overrides: tests, CI
CACHE = os.path.join(DATA, "cache")
PLUGINS = os.environ.get("PLUGINS_VAULT") or os.path.join(ROOT, "plugins")
REGISTRY_URL = "https://raw.githubusercontent.com/obsidianmd/obsidian-releases/master/community-plugins.json"
UA = "plugin-registry-pipeline"
_token = None


def token():
    """GitHub token from the gh CLI. Never printed or written to disk."""
    global _token
    if _token is None:
        _token = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, check=True).stdout.strip()
        if not _token:
            sys.exit("gh auth token returned nothing; run `gh auth login`")
    return _token


def jpath(name):
    return os.path.join(DATA, name)


def load_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(obj, f, indent=1, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


def write_text(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, path)


def safe_name(s):
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", s).strip(" .") or "_"


def plugin_dir(pid):
    sid = safe_name(pid)
    shard = sid[0].lower() if sid[0].isalnum() else "_"
    return os.path.join(PLUGINS, shard, sid)


def http(url, data=None, headers=None, retries=6):
    h = {"User-Agent": UA}
    h.update(headers or {})
    body = json.dumps(data).encode() if data is not None else None
    for attempt in range(retries):
        req = urllib.request.Request(url, data=body, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            if e.code == 304:
                return 304, dict(e.headers), b""
            if e.code in (403, 429, 502, 503, 504) and attempt < retries - 1:
                wait = int(e.headers.get("Retry-After", 0)) or min(2 ** attempt * 5, 120)
                print(f"  http {e.code}, sleeping {wait}s", file=sys.stderr)
                time.sleep(wait)
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            if attempt == retries - 1:
                raise
            time.sleep(min(2 ** attempt * 3, 60))
    raise RuntimeError("unreachable")


def graphql(query):
    status, _, raw = http(
        "https://api.github.com/graphql",
        data={"query": query},
        headers={"Authorization": f"Bearer {token()}", "Content-Type": "application/json"},
    )
    out = json.loads(raw)
    if out.get("data") is None:
        raise RuntimeError(f"graphql failed: {str(out)[:400]}")
    return out


def git_env():
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_CONFIG_COUNT"] = "2"
    env["GIT_CONFIG_KEY_0"] = "http.extraheader"
    import base64
    env["GIT_CONFIG_VALUE_0"] = "Authorization: Basic " + base64.b64encode(f"x-access-token:{token()}".encode()).decode()
    env["GIT_CONFIG_KEY_1"] = "core.longpaths"
    env["GIT_CONFIG_VALUE_1"] = "true"
    return env


def select(entries, args):
    """Apply --ids / --limit to a list of dicts with an 'id' key."""
    if args.ids:
        want = set(args.ids.split(","))
        entries = [e for e in entries if e["id"] in want]
    if args.limit:
        entries = entries[: args.limit]
    return entries


def add_common_args(ap):
    ap.add_argument("--limit", type=int, default=0, help="only first N plugins (testing)")
    ap.add_argument("--ids", default="", help="comma-separated plugin ids")
