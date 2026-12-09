"""Pick 50 comparison ids: 30 most-installed + 20 with short READMEs (mid-popularity). Prints comma-separated ids."""
import os
from common import *

repos = [e for e in load_json(jpath("repos.json"), []) if e.get("exists") and not e.get("archived") and e.get("readmeName")]
repos.sort(key=lambda e: -(e.get("installations") or 0))
top = repos[:30]
weak = []
for e in repos[30:3000]:
    rp = os.path.join(plugin_dir(e["id"]), f"{safe_name(e['id'])} - README.md")
    if os.path.exists(rp) and len(open(rp, encoding="utf-8", errors="replace").read()) < 600:
        weak.append(e)
    if len(weak) == 20:
        break
print(",".join(e["id"] for e in top + weak))
