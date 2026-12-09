"""Stage 4: generate one hub note per plugin (+ Plugins.base). Hub = unique basename <id>.md."""
import argparse
from common import *


def y(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if v is None:
        return "null"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, list):
        return "[" + ", ".join(json.dumps(x, ensure_ascii=False) for x in v) + "]"
    return json.dumps(str(v), ensure_ascii=False)


def load_cards():
    p = os.path.join(DATA, "profiles", "merged.jsonl")
    if not os.path.exists(p):
        return {}
    return {r["id"]: r for r in (json.loads(l) for l in open(p, encoding="utf-8") if l.strip())}


CARDS = load_cards()


def vault_rel(path):
    return os.path.relpath(path, ROOT).replace(os.sep, "/")


def list_md(folder, limit=200):
    out = []
    for dp, dn, fn in os.walk(folder):
        dn.sort()
        for f in sorted(fn):
            if f.lower().endswith(".md"):
                out.append(os.path.join(dp, f))
    return out[:limit]


def hub(e):
    sid = safe_name(e["id"])
    d = plugin_dir(e["id"])
    readme = os.path.join(d, f"{sid} - README.md")
    has_readme = os.path.exists(readme)
    fm = {
        "type": "obsidian-plugin", "id": e["id"], "name": e["name"], "author": e["author"],
        "description": e["description"], "repo": e["repo"], "url": e["url"],
        "exists": e.get("exists", False), "archived": e.get("archived"), "stars": e.get("stars"),
        "pushedAt": e.get("pushedAt"), "downloads": e.get("downloads"), "releaseUpdated": e.get("releaseUpdated"), "license": e.get("license"), "topics": e.get("topics", []),
        "version": e.get("version"), "minAppVersion": e.get("minAppVersion"), "isDesktopOnly": e.get("isDesktopOnly"),
        "hasDocs": bool(e.get("hasDocs")), "hasWiki": bool(e.get("hasWiki")), "hasDocsOrWiki": bool(e.get("hasDocsOrWiki")),
        "hasReadme": has_readme, "categories": e.get("categories", []), "onSite": e.get("onSite", False),
        "rating": round(e["rating"], 1) if e.get("rating") is not None else None, "health": e.get("health"),
        "installations": e.get("installations"), "securityStatus": e.get("securityStatus"),
        "official": e.get("official"), "latestReleaseAt": e.get("latestReleaseAt"),
    }
    card = CARDS.get(e["id"])
    if card:
        rq = card.get("requirements") or {}
        fm.update({"apiKey": rq.get("api_key"), "externalService": rq.get("external_service"),
                   "needsOtherPlugins": rq.get("needs_other_plugins") or [], "readmeQuality": card.get("readme_quality"),
                   "profileReview": bool(card.get("review"))})
    lines = ["---"] + [f"{k}: {y(v)}" for k, v in fm.items()] + ["---", "", f"# {e['name']}", "", e["description"], "",
                                                                  f"[GitHub]({e['url']}) · by {e['author']}", ""]
    if card:
        lines += ["## Summary", "", card.get("summary", ""), ""]
        if card.get("problem"):
            lines += ["**Problem it solves:** " + card["problem"], ""]
        if card.get("features"):
            lines += ["## Features", ""] + [f"- {x}" for x in card["features"]] + [""]
        if card.get("use_cases"):
            lines += ["## Use cases", ""] + [f"- {x}" for x in card["use_cases"]] + [""]
        bits = []
        if rq.get("api_key"):
            bits.append({"required": "key or account **required**", "optional": "key or account optional", "none": "no key needed"}.get(rq["api_key"], rq["api_key"]))
        if rq.get("external_service"):
            bits.append(f"service: {rq['external_service']}")
        if rq.get("needs_other_plugins"):
            bits.append("needs plugins: " + ", ".join(rq["needs_other_plugins"]))
        if e.get("isDesktopOnly"):
            bits.append("desktop only")
        if bits:
            lines += ["**Requirements:** " + " · ".join(bits), ""]
    if not e.get("exists"):
        lines += [f"> Repository not found ({e.get('reason', 'unknown')}).", ""]
    if has_readme:
        lines += ["## README", "", f"[[{sid} - README]]", ""]
    for kind, label in (("docs", "Docs"), ("wiki", "Wiki")):
        files = list_md(os.path.join(d, kind))
        if files:
            lines += [f"## {label}", ""]
            lines += [f"- [[{vault_rel(p)[:-3]}|{os.path.relpath(p, os.path.join(d, kind)).replace(os.sep, '/')[:-3]}]]" for p in files]
            lines.append("")
    return os.path.join(d, f"{sid}.md"), "\n".join(lines)


BASE = """filters:
  and:
    - 'type == "obsidian-plugin"'
properties:
  stars:
    displayName: Stars
  pushedAt:
    displayName: Last push
views:
  - type: table
    name: All plugins
    order:
      - file.name
      - author
      - description
      - categories
      - rating
      - health
      - installations
      - securityStatus
      - apiKey
      - hasDocsOrWiki
      - archived
    sort:
      - property: installations
        direction: DESC
  - type: table
    name: No key needed
    filters:
      and:
        - 'apiKey == "none"'
        - archived == false
    order:
      - file.name
      - description
      - categories
      - rating
      - installations
    sort:
      - property: installations
        direction: DESC
  - type: table
    name: Key or account required
    filters:
      and:
        - 'apiKey == "required"'
        - archived == false
    order:
      - file.name
      - description
      - externalService
      - installations
    sort:
      - property: installations
        direction: DESC
  - type: table
    name: Top rated
    filters:
      and:
        - 'rating >= 60'
        - 'health >= 70'
        - 'securityStatus != "caution"'
        - archived == false
    order:
      - file.name
      - categories
      - rating
      - health
      - installations
    sort:
      - property: rating
        direction: DESC
  - type: table
    name: With docs or wiki
    filters:
      and:
        - hasDocsOrWiki == true
    order:
      - file.name
      - author
      - description
      - hasDocs
      - hasWiki
  - type: table
    name: Not on the community site
    filters:
      and:
        - onSite == false
    order:
      - file.name
      - description
"""


def main():
    ap = argparse.ArgumentParser()
    add_common_args(ap)
    args = ap.parse_args()
    repos = select(load_json(jpath("repos.json"), []), args)
    seen = set()
    for e in repos:
        path, text = hub(e)
        base = os.path.basename(path).lower()
        assert base not in seen, f"duplicate hub basename {base}"
        seen.add(base)
        write_text(path, text)
    write_text(os.path.join(ROOT, "Plugins.base"), BASE)
    print(f"hub notes written: {len(repos)}")


if __name__ == "__main__":
    main()
