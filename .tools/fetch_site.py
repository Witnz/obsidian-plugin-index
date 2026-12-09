"""Stage 1c: pull categories + quality signals from the community site's own search backend.

The site (community.obsidian.md) embeds a search-only Typesense config in its HTML; its own
front end uses it. We read that config at run time (never stored, never logged) and page through
the `entries` collection once. Keep it light: one sweep, ~50 requests, one request at a time.
Undocumented API: this stage is optional and failures are non-fatal for the pipeline.
"""
import json, re
from urllib.parse import urlencode
from common import *

SITE = "https://community.obsidian.md/"
CFG_RX = re.compile(r'apiKey\\+"?:\\+"([^"\\]+)\\+"?,\\+"?url\\+"?:\\+"([^"\\]+)')
KEEP = ("tags", "rating", "health", "installations", "downloads", "security_status", "latest_release_at",
        "created_at", "github_pushed_at", "official", "short_desc", "authors", "name", "id")
PER_PAGE = 250


def config():
    _, _, raw = http(SITE)
    m = CFG_RX.search(raw.decode("utf-8", "replace"))
    if not m:
        raise RuntimeError("search config not found in site HTML (site changed?)")
    return m.group(1), m.group(2)


def main():
    key, url = config()
    docs, page, found = {}, 1, None
    while True:
        qs = urlencode({"q": "*", "query_by": "name", "filter_by": "type:=plugin", "per_page": PER_PAGE,
                        "page": page, "sort_by": "sort_id:asc"})
        _, _, raw = http(f"{url}/collections/entries/documents/search?{qs}", headers={"X-TYPESENSE-API-KEY": key})
        j = json.loads(raw)
        found = j.get("found", found)
        hits = j.get("hits", [])
        for h in hits:
            d = h["document"]
            docs[d["slug"]] = {k: d.get(k) for k in KEEP}
        print(f"  page {page}: {len(hits)} hits, {len(docs)}/{found}", flush=True)
        if len(hits) < PER_PAGE or len(docs) >= found:
            break
        page += 1
        time.sleep(0.5)
    if len(docs) < (found or 0) * 0.98:
        print(f"WARNING: got {len(docs)} of {found}; paging may be capped", file=sys.stderr)
    save_json(jpath("site.json"), docs)
    print(f"site: {len(docs)} plugins")


if __name__ == "__main__":
    main()
