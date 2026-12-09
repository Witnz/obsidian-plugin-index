"""Markdown run summary for $GITHUB_STEP_SUMMARY, from <PLUGINS_DATA>/delta/result.json (written by refresh.py).
Prints something sensible when the run stopped before writing a result (guard, no-go)."""
import json, os, sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from common import DATA


def load(*parts):
    try:
        with open(os.path.join(DATA, *parts), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def cell(ids, n=12):
    ids = list(ids or [])
    return ", ".join(f"`{i}`" for i in ids[:n]) + (f" … (+{len(ids) - n})" if len(ids) > n else "") if ids else "none"


def render(res, plan):
    out = ["## Refresh run", ""]
    if not res:
        reason = (plan or {}).get("reason")
        out.append(f"No result written: {reason or 'stopped before processing (see the log)'}.")
        return "\n".join(out) + "\n"
    c = res.get("counts") or {}
    out += [f"**{res.get('reason')}** (mode `{res.get('mode')}`)", "",
            "| | |", "|---|---|",
            f"| processed | {len(res.get('ids') or [])} |",
            f"| added / updated / meta changed | {c.get('added', 0)} / {c.get('updated', 0)} / {c.get('meta_changed', 0)} |",
            f"| removed upstream (flagged delisted) | {len(res.get('removed') or [])} |",
            f"| incomplete, re-queued | {len(res.get('incomplete') or [])} |",
            f"| still queued | {len(res.get('pending') or [])} |",
            f"| parked after repeated failures | {len(res.get('parked') or [])} |", ""]
    if res.get("gateway_unavailable"):
        out += [f"> **Model gateway unavailable** (quota used up or outage): {res.get('cards_deferred', 0)} plugin(s) were published "
                "without a card. They are re-queued and this does not count against them.", ""]
    for key, title in (("incomplete", "Incomplete this run"), ("parked", "Parked (needs a look)")):
        if res.get(key):
            out += [f"**{title}:** {cell(res[key])}", ""]
    return "\n".join(out) + "\n"


if __name__ == "__main__":
    sys.stdout.write(render(load("delta", "result.json"), load("plan.json")))
