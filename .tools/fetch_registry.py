"""Stage 1: fetch community-plugins.json (ETag aware) and report the diff."""
import json, argparse
from common import *


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    state = load_json(jpath("state.json"), {})
    hdrs = {}
    if state.get("registry_etag") and not args.force and os.path.exists(jpath("registry.json")):
        hdrs["If-None-Match"] = state["registry_etag"]
    status, h, raw = http(REGISTRY_URL, headers=hdrs)
    if status == 304:
        print("registry unchanged (304)")
        return
    new = json.loads(raw)
    assert isinstance(new, list) and new and all("id" in e and "repo" in e for e in new), "unexpected registry shape"
    old = load_json(jpath("registry.json"), [])
    oi, ni = {e["id"] for e in old}, {e["id"] for e in new}
    ids = [e["id"] for e in new]
    assert len(ids) == len(set(ids)), "duplicate plugin ids in registry"
    save_json(jpath("registry.json"), new)
    state["registry_etag"] = h.get("ETag") or h.get("Etag")
    state["registry_fetched"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    save_json(jpath("state.json"), state)
    print(f"registry: {len(new)} plugins; added {len(ni - oi)}, removed {len(oi - ni)}")


if __name__ == "__main__":
    main()
