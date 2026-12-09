"""Print a few profile cards from data/profiles/<tag>.jsonl for eyeballing: python show_cards.py large glmflash [n]"""
import json, sys
from common import *

n = int(sys.argv[-1]) if sys.argv[-1].isdigit() else 3
for tag in [a for a in sys.argv[1:] if not a.isdigit()]:
    rows = [json.loads(l) for l in open(os.path.join(DATA, "profiles", f"{tag}.jsonl"), encoding="utf-8")]
    print(f"===== {tag}: {len(rows)} cards")
    for r in rows[:n]:
        print(f"- {r['id']}: {r['summary']}\n  problem: {r['problem']}\n  use: {r['use_cases'][:2]}\n  req: {r['requirements']} | {r['readme_quality']} | features {len(r['features'])}")
