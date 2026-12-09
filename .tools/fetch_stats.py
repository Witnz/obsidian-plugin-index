"""Stage 1b: fetch community-plugin-stats.json (ETag aware); keep only downloads + updated per plugin id.

`updated` is a Unix timestamp in ms (probably the latest release time); validate_repos.py uses a
change in it as the trigger to revalidate a plugin between weekly full sweeps.
"""
import json
from common import *

URL = "https://raw.githubusercontent.com/obsidianmd/obsidian-releases/master/community-plugin-stats.json"


def main():
    state = load_json(jpath("state.json"), {})
    hdrs = {}
    if state.get("stats_etag") and os.path.exists(jpath("stats.json")):
        hdrs["If-None-Match"] = state["stats_etag"]
    status, h, raw = http(URL, headers=hdrs)
    if status == 304:
        print("stats unchanged (304)")
        return
    src = json.loads(raw)
    out = {k: {"downloads": v.get("downloads"), "updated": v.get("updated")} for k, v in src.items() if isinstance(v, dict)}
    save_json(jpath("stats.json"), out)
    state["stats_etag"] = h.get("ETag") or h.get("Etag")
    save_json(jpath("state.json"), state)
    print(f"stats: {len(out)} plugins")


if __name__ == "__main__":
    main()
