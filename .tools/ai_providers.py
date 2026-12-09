"""Extract supported AI providers per plugin from READMEs (regex, no model). Writes data/profiles/ai_providers.json."""
import sys, re, collections; sys.path.insert(0,'.')
from common import *
from profile import PROFILES
P={ # name: (kind, regex)
 "OpenAI":("api",r"\bopenai\b(?!-?compat)|\bchatgpt\b|\bgpt-?[345]"),"Anthropic":("api",r"\banthropic\b|\bclaude\b(?!\s*code)"),
 "Gemini":("api",r"\bgemini\b(?!\s*cli)|google ai studio"),"Mistral":("api",r"\bmistral\b"),"DeepSeek":("api",r"\bdeepseek\b"),
 "Groq":("api",r"\bgroq\b"),"OpenRouter":("api",r"\bopenrouter\b"),"Azure OpenAI":("api",r"azure openai|azure ai"),
 "Bedrock":("api",r"\bbedrock\b"),"Cohere":("api",r"\bcohere\b"),"Perplexity":("api",r"\bperplexity\b"),"xAI/Grok":("api",r"\bgrok\b|\bxai\b"),
 "Qwen":("api",r"\bqwen\b|dashscope|通义"),"Kimi/Moonshot":("api",r"\bkimi\b|moonshot"),"Zhipu/GLM":("api",r"\bglm\b|zhipu|智谱"),
 "SiliconFlow":("api",r"siliconflow|硅基"),"HuggingFace":("api",r"hugging\s?face"),"Together":("api",r"together\.?\s?ai"),
 "Ollama":("local",r"\bollama\b"),"LM Studio":("local",r"lm\s?studio"),"llama.cpp":("local",r"llama\.cpp|llamafile"),"vLLM":("local",r"\bvllm\b"),
 "LocalAI":("local",r"\blocalai\b"),"GPT4All":("local",r"gpt4all"),"Open WebUI":("local",r"open\s?webui"),"KoboldCpp":("local",r"koboldcpp"),
 "Claude Code":("cli",r"claude[\s-]code"),"Codex CLI":("cli",r"\bcodex\b"),"Gemini CLI":("cli",r"gemini[\s-]cli"),"OpenCode":("cli",r"\bopencode\b"),
 "Antigravity":("cli",r"antigravity"),"Copilot CLI":("cli",r"copilot[\s-]cli"),"Cursor Agent":("cli",r"cursor[\s-]agent"),"Aider":("cli",r"\baider\b"),
 "OpenAI-compatible":("compat",r"openai[\s-]compatible|openai[\s-]style|openai[\s-]format|compatible with openai|兼容"),
}
RX={k:(v[0],re.compile(v[1],re.I)) for k,v in P.items()}
AIW=re.compile(r"\b(llm|large language model|ai[\s-]powered|ai assistant|chatbot|generative|embedding|chat with)\b|\bAI\b",re.I)
res={}
for e in load_json(jpath("repos.json"),[]):
    pid=e["id"]; rp=os.path.join(plugin_dir(pid),f"{safe_name(pid)} - README.md")
    if not os.path.exists(rp): continue
    t=open(rp,encoding="utf-8",errors="replace").read()
    hit={k:len(rx.findall(t)) for k,(kind,rx) in RX.items()}; hit={k:n for k,n in hit.items() if n}
    if not hit or sum(hit.values())<3 or len(AIW.findall(t))<3: continue
    kinds=collections.defaultdict(list)
    for k in hit: kinds[P[k][0]].append(k)
    res[pid]={"providers":sorted(hit,key=lambda k:-hit[k]),"kinds":{k:sorted(v) for k,v in kinds.items()},
              "keyless_path":bool(kinds.get("local")),"cli_only":bool(kinds.get("cli")) and not kinds.get("api") and not kinds.get("local") and not kinds.get("compat")}
write_text(os.path.join(PROFILES,"ai_providers.json"),json.dumps(res,indent=1,ensure_ascii=False))
print("AI plugins detected:",len(res),"| with local/keyless path:",sum(v["keyless_path"] for v in res.values()),"| cli-only:",sum(v["cli_only"] for v in res.values()))
c=collections.Counter(p for v in res.values() for p in v["providers"]); print(c.most_common(14))
for i in ["sillage","claudian-api","exo-agent","openyolo","wesight","alt2obsidian","antigravity","understory"]:
    v=res.get(i); print(i,"->",(v["providers"][:7],"keyless" if v["keyless_path"] else ("cli-only" if v["cli_only"] else "key/account")) if v else "not detected")
