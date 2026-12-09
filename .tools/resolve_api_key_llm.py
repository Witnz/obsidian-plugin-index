"""Tie-break needs_api_key for leftover ids with one strict-definition Large pass. Appends to api_key_overrides.json."""
import sys, tempfile; sys.path.insert(0,'.')
from concurrent.futures import ThreadPoolExecutor
from common import *
import profile as P
P.SYSTEM = "You judge one fact about Obsidian plugins from their README. Use only the supplied text; never call tools; output ONLY a JSON array, no prose, no code fences."
P.SCHEMA = ('For each plugin return {"id": string (copy exactly), "needs_api_key": true|false, "evidence": string (<=15 words quoting or paraphrasing the README)}.\n'
 'needs_api_key is TRUE only if the plugin\'s CORE function cannot work unless the user supplies their own API key, token, or paid/registered account for an external service. '
 'FALSE if no key is needed, if keys are optional or only for extra integrations, or if the plugin only talks to a local app or the vault.')
left = load_json(os.path.join(P.PROFILES,"api_key_leftover.json"), [])
repos = {e["id"]: e for e in load_json(jpath("repos.json"), [])}
cards = [P.card_input(repos[i]) for i in left]
cards = [{"id":c["id"],"name":c["name"],"description":c["description"],"readme_excerpt":c["readme_excerpt"]} for c in cards]
batches = [cards[i:i+20] for i in range(0, len(cards), 20)]
res = {}
def go(b):
    for a in range(3):
        with tempfile.TemporaryDirectory(prefix="vibe-profile-") as w:
            try: out,_,_,_ = P.run_vibe(b, "mistral-large-4", w)
            except Exception as e: out=[]
        if out: return out
        time.sleep(15)
    return []
with ThreadPoolExecutor(4) as ex:
    for out in ex.map(go, batches):
        for r in out:
            if isinstance(r,dict) and isinstance(r.get("needs_api_key"),bool): res[r["id"]]=r
ovp = os.path.join(P.PROFILES,"api_key_overrides.json"); ov = load_json(ovp, {})
for i,r in res.items(): ov[i]={"value":r["needs_api_key"],"reason":"large strict pass: "+str(r.get("evidence",""))[:120]}
write_text(ovp, json.dumps(ov, indent=1))
print("asked",len(left),"answered",len(res),"-> true",sum(r["needs_api_key"] for r in res.values()),"false",sum(not r["needs_api_key"] for r in res.values()),"| overrides total",len(ov))
