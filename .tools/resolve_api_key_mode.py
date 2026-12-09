"""Tri-state key mode (required|optional|none) for every plugin. Plugins with no key/token/login/api term in the README are 'none' for free;
the rest get one strict Large pass. Writes data/profiles/api_key_mode.json (resumable)."""
import sys, re, tempfile; sys.path.insert(0,'.')
from concurrent.futures import ThreadPoolExecutor
from common import *
import profile as P
KEY=re.compile(r"api[\s_-]?keys?|api[\s_-]?tokens?|access[\s_-]?tokens?|secret[\s_-]?keys?|personal access token|bearer|client[\s_-]?secret|license[\s_-]?key|\btoken\b|credentials?|sign[\s_-]?up|log[\s_-]?in|sign[\s_-]?in|\baccounts?\b|subscription|\bapi key|\bapi[\s_-]?secret",re.I)
P.SYSTEM="You classify one fact about Obsidian plugins from their README. Use only the supplied text; never call tools; output ONLY a JSON array, no prose, no code fences."
P.SCHEMA=('For each plugin return {"id": string (copy exactly), "api_key": "required"|"optional"|"none", "evidence": string (<=15 words)}.\n'
 'required = the plugin\'s CORE function cannot work unless the user supplies their own API key/token or a registered/paid account for an external service. Includes: login/subscription for a hosted service the plugin depends on; a free key that is still required for core data (TMDB, OMDb); a plugin that drives a local AI CLI needing a signed-in account when no local-model path is documented.\n'
 'optional = a key/token/account is supported but core works without it: optional AI or sync add-on, optional Pro/license key, optional higher rate limits, OR core AI works with either a key OR a local model (Ollama, LM Studio, etc.).\n'
 'none = no key, token or account involved; or only your own server/local app is needed and no key is mentioned.')
arg=lambda k: sys.argv[sys.argv.index(k)+1] if k in sys.argv else None
only=set(arg("--ids").split(",")) if arg("--ids") else None        # CI: classify just these plugins
runner=P.run_gateway if arg("--backend")=="gateway" else P.run_vibe
repos=[e for e in load_json(jpath("repos.json"),[]) if e.get("exists") and not e.get("archived") and e.get("readmeName")
       and (only is None or e["id"] in only)]
if only is None and "--allow-bulk" not in sys.argv and not P.vault_ready(repos):
    sys.exit("refusing to classify the whole catalog: READMEs are missing from the vault (a missing README would be recorded as 'none'). Pass --ids or --allow-bulk.")
out=os.path.join(P.PROFILES,"api_key_mode.json"); res=load_json(out,{})
cand=[]
for e in repos:
    if e["id"] in res: continue
    rp=os.path.join(plugin_dir(e["id"]),f"{safe_name(e['id'])} - README.md")
    t=open(rp,encoding="utf-8",errors="replace").read() if os.path.exists(rp) else ""
    if KEY.search(t+" "+e["description"]): cand.append(e)
    else: res[e["id"]]={"mode":"none","reason":"no key/token/account/api terms"}
print("free none:",sum(1 for v in res.values() if v["reason"].startswith("no key")),"| need model:",len(cand),flush=True)
if "--dry" in sys.argv: sys.exit()
cards=[]
for e in cand:
    c=P.card_input(e); full=P.clean_readme(open(os.path.join(plugin_dir(e["id"]),f"{safe_name(e['id'])} - README.md"),encoding="utf-8",errors="replace").read()) if False else c["readme_excerpt"]
    ls=[l.strip()[:200] for l in full.split("\n") if l.strip() and KEY.search(l)][:8]
    cards.append({"id":c["id"],"name":c["name"],"description":c["description"][:200],"key_related_lines":ls})
batches=[cards[i:i+40] for i in range(0,len(cards),40)]
import threading; lock=threading.Lock(); done=[0]
def go(b):
    for a in range(3):
        with tempfile.TemporaryDirectory(prefix="vibe-profile-") as w:
            try: o,_,_,_=runner(b,"mistral-large-4",w)
            except Exception: o=[]
        if o: break
        time.sleep(15)
    with lock:
        for r in o:
            if isinstance(r,dict) and r.get("api_key") in ("required","optional","none"): res[r["id"]]={"mode":r["api_key"],"reason":"large tri-state: "+str(r.get("evidence",""))[:110]}
        done[0]+=1; write_text(out,json.dumps(res,indent=1)); print(f"  {done[0]}/{len(batches)} batches, {len(res)} total",flush=True)
with ThreadPoolExecutor(6) as ex: list(ex.map(go,batches))
print("done",len(res))


