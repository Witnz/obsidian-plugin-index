"""Resolve needs_api_key disagreements between models with README keyword evidence.
Writes data/profiles/api_key_overrides.json {id: {value, reason}} and data/profiles/api_key_leftover.json (ids needing a model)."""
import sys, re, collections; sys.path.insert(0,'.')
from common import *
from profile import PROFILES
M=[json.loads(l) for l in open(os.path.join(PROFILES,"merged.jsonl"),encoding="utf-8")]
dis=[r["id"] for r in M if any(x.startswith("needs_api_key") for x in r["review"])]
KEY=re.compile(r"api[\s_-]?keys?|api[\s_-]?tokens?|access[\s_-]?tokens?|secret[\s_-]?keys?|personal access token|bearer|client[\s_-]?secret|\bPAT\b|license[\s_-]?key|\btoken\b|credentials?|sign[\s_-]?up|log[\s_-]?in|\bapi\b", re.I)
STRONG=re.compile(r"(requires?|need|needs|must|enter|paste|provide|set|add|obtain|get|generate|create)\W+(?:\w+\W+){0,4}?(api[\s_-]?key|api[\s_-]?token|access[\s_-]?token|secret[\s_-]?key|token)", re.I)
OPT=re.compile(r"optional|no (api )?(key|account|sign)|without (an? )?(api )?(key|account)|free of charge", re.I)
ov, left = {}, []
why=collections.Counter()
for pid in dis:
    rp=os.path.join(plugin_dir(pid), f"{safe_name(pid)} - README.md")
    t=open(rp,encoding="utf-8",errors="replace").read() if os.path.exists(rp) else ""
    hits=len(KEY.findall(t)); strong=len(STRONG.findall(t)); opt=len(OPT.findall(t))
    if hits==0: ov[pid]={"value":False,"reason":"no key/token/login/api terms in README"}; why["no-terms"]+=1
    elif strong>=2 and opt==0: ov[pid]={"value":True,"reason":f"{strong} explicit 'need/enter/provide ... key/token' statements"}; why["strong-yes"]+=1
    else: left.append(pid); why["leftover"]+=1
write_text(os.path.join(PROFILES,"api_key_overrides.json"),json.dumps(ov,indent=1))
write_text(os.path.join(PROFILES,"api_key_leftover.json"),json.dumps(left))
print(len(dis),dict(why))
