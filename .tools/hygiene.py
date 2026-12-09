"""Markdown hygiene + chunking v2 for the plugin search index. Standard library only.

clean(text)            strip noise from README/docs markdown (code fences untouched)
chunk_doc(text, ...)   section-aware chunks; fenced code stays whole; each chunk gets a kind
python hygiene.py --stats [--root DIR]   measure the effect on the corpus (writes nothing)
"""
import html, os, re, sys, hashlib, collections

TARGET, MINC, CODE_MAX, MIN_KEEP = 1200, 250, 1500, 60
KEEP_KINDS = {"content", "privacy"}

FENCE = re.compile(r"^[ \t]{0,3}(```+|~~~+)[^\n]*\n.*?(?:^[ \t]{0,3}\1[ \t]*$|\Z)", re.S | re.M)
FRONTMATTER = re.compile(r"\A\ufeff?---[ \t]*\n.*?\n---[ \t]*(?:\n|\Z)", re.S)
COMMENT = re.compile(r"<!--.*?-->", re.S)
SCRIPTISH = re.compile(r"<(script|style)\b.*?</\1\s*>", re.S | re.I)
INLINE = re.compile(r"`[^`\n]+`")
BADGE_LINK = re.compile(r"\[!\[[^\]]*\]\([^)]*\)\]\([^)]*\)")
BADGE_REF = re.compile(r"\[!\[[^\]]*\]\[[^\]]*\]\]\[[^\]]*\]")
IMG_MD = re.compile(r"!\[([^\]]*)\]\((?:[^()\s]|\([^)]*\))*(?:\s+\"[^\"]*\")?\)")
IMG_REF = re.compile(r"!\[([^\]]*)\]\[[^\]]*\]")
IMG_HTML = re.compile(r"<img\b[^>]*>", re.I)
ALT_ATTR = re.compile(r"""alt\s*=\s*["']([^"']*)["']""", re.I)
TOC_LINE = re.compile(r"^[ \t]*[-*+][ \t]*\[[^\]]*\]\(#[^)]*\)[ \t]*$", re.M)
LINK = re.compile(r"\[([^\]]*)\]\((?:[^()\s]|\([^)]*\))*(?:\s+\"[^\"]*\")?\)")
LINK_REF = re.compile(r"\[([^\]]+)\]\[[^\]]*\]")
REFDEF = re.compile(r"^[ \t]*\[[^\]]+\]:[ \t]+\S+.*$", re.M)
AUTOLINK = re.compile(r"<https?://[^>\s]+>")
URL = re.compile(r"https?://[^\s)>\]\"']+")
BR = re.compile(r"<br\s*/?>", re.I)
HTML_TAG = re.compile(r"</?[a-zA-Z][a-zA-Z0-9:-]*(?:\s[^<>]*)?/?>")
HR = re.compile(r"^[ \t]*([-*_][ \t]*){3,}$")
FUND = re.compile(r"buy ?me ?a ?(coffee|beer)|ko-fi|patreon|paypal\.me|github\.com/sponsors|liberapay|"
                  r"support (my|the) (work|development)|if you (like|enjoy|find) (this|it)", re.I)
EMOJI = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F\u200d]")
TABLE_SEP = re.compile(r"^[ \t]*\|?[ \t]*:?-{2,}:?[ \t]*(\|[ \t]*:?-{2,}:?[ \t]*)*\|?[ \t]*$")
HEADING = re.compile(r"^(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*$")
GENERIC_ALT = re.compile(r"^(screenshot|image|img|gif|demo|preview|badge|logo|banner|icon|picture)\b", re.I)

CATS = [  # first match on the last heading wins; order matters
    ("privacy", re.compile(r"privacy|disclosure|network use|telemetry|security", re.I)),
    ("license", re.compile(r"\blicen[sc]e[sd]?\b|^copyright\b|^legal( notices?)?$", re.I)),
    # versions: 'v2', '1.2.3', '1.2 - 2026-01-01', or a bare '1.2'. NOT '2.4 Canon status' (a numbered section).
    ("changelog", re.compile(r"change ?log|release notes?|version history|what'?s new|(^|\s)releases?$|"
                             r"^v\d+(\.\d+)*\b|^\d+\.\d+\.\d+\b|^\d+\.\d+\s*[-–—(]\s*\d|^\d+\.\d+$|"
                             r"^(added|changed|fixed|removed|deprecated|unreleased|bug fixes?)$", re.I)),
    ("contributing", re.compile(r"contribut|^development|developing|build(ing)? from source|for developers|"
                                r"^testing$|pull requests?|^build$|^release process", re.I)),
    ("support", re.compile(r"^(support( this| the| my| me)?( project| work| plugin| development| author)?|sponsors?(hip)?|"
                           r"donat\w*|funding|buy me.*|.*coffee.*|thanks?( to.*)?|credits?|acknowledg\w*|authors?|"
                           r"contact( me)?|star history|.*like this.*)$", re.I)),
    ("toc", re.compile(r"table of contents|^contents$|^toc$", re.I)),
    ("install", re.compile(r"install|^manual$|^manual (setup|steps?)$|brat\b|community plugins? (browser|store)", re.I)),
]
MIXED = re.compile(r"usage|\buse\b|using|configur|settings?|getting started|quick ?start|how to|features?|commands?", re.I)
INHERIT = ("contributing", "license", "changelog", "support", "install")  # a parent heading of these excludes its children
FILE_KIND = [   # whole-file kinds from the file name stem (docs/wiki only; anchored so 'history-service.md' is not a changelog)
    ("changelog", re.compile(r"^(changelog|changes|release[-_ ]?notes?|releases?|history|news|version[-_ ]history|whats?[-_ ]new)$|"
                             r"^v?\d+\.\d+(\.\d+)*([-_.].*)?$", re.I)),
    ("contributing", re.compile(r"^(contributing|contributors?|development|dev[-_ ]?guide|building)$", re.I)),
    ("license", re.compile(r"^(licen[sc]e|licen[sc]ing|copying|notice)$", re.I)),
    ("support", re.compile(r"^(sponsors?|funding|donat\w*|credits|authors|thanks)$", re.I)),
]


def _alt_keep(alt):
    alt = alt.strip()
    return alt if len(alt.split()) >= 3 and not GENERIC_ALT.match(alt) else ""


def _cells(line):
    parts = re.split(r"(?<!\\)\|", line.strip())
    if parts and parts[0].strip() == "":
        parts = parts[1:]
    if parts and parts[-1].strip() == "":
        parts = parts[:-1]
    return [c.strip().replace("\\|", "|") for c in parts]


def _tables(text):
    lines, out, i = text.split("\n"), [], 0
    while i < len(lines):
        if "|" in lines[i] and i + 1 < len(lines) and TABLE_SEP.match(lines[i + 1]) and "|" in lines[i + 1]:
            header = _cells(lines[i]); i += 2
            while i < len(lines) and lines[i].strip() and "|" in lines[i]:
                cells = _cells(lines[i]); i += 1
                if any(h for h in header):
                    parts = [f"{h}: {c}" if h else c for h, c in zip(header, cells) if c]
                else:
                    parts = [c for c in cells if c]
                if parts:
                    out.append("; ".join(parts))
            out.append("")
        else:
            out.append(lines[i]); i += 1
    return "\n".join(out)


def _clean_prose(seg):
    seg = COMMENT.sub("", seg)
    seg = SCRIPTISH.sub("", seg)
    codes = []
    def hold(m):
        codes.append(m.group(0)); return f"\x00{len(codes) - 1}\x00"
    seg = INLINE.sub(hold, seg)
    seg = BADGE_LINK.sub("", seg)
    seg = BADGE_REF.sub("", seg)
    seg = IMG_MD.sub(lambda m: _alt_keep(m.group(1)), seg)
    seg = IMG_REF.sub(lambda m: _alt_keep(m.group(1)), seg)
    seg = IMG_HTML.sub(lambda m: _alt_keep((ALT_ATTR.search(m.group(0)) or [None, ""])[1]), seg)
    seg = TOC_LINE.sub("", seg)
    seg = AUTOLINK.sub("", seg)
    seg = LINK.sub(r"\1", seg)
    seg = LINK_REF.sub(r"\1", seg)
    seg = REFDEF.sub("", seg)
    seg = BR.sub(" ", seg)
    seg = HTML_TAG.sub("", seg)
    seg = URL.sub("", seg)
    seg = _tables(seg)
    seg = html.unescape(seg).replace("\xa0", " ")
    seg = EMOJI.sub("", seg)
    lines = []
    for line in seg.split("\n"):
        s = line.strip()
        if HR.match(s) or (s and FUND.search(s) and len(s) < 220):
            continue
        if s and not re.search(r"\w", s.replace("\x00", "")) and not s.startswith("#"):
            continue
        lines.append(line.rstrip())
    seg = "\n".join(lines)
    return re.sub(r"\x00(\d+)\x00", lambda m: codes[int(m.group(1))], seg)


def clean(text):
    """Clean markdown; fenced code blocks are preserved byte for byte."""
    text = FRONTMATTER.sub("", text.replace("\x00", "").replace("\x01", ""), count=1)   # \x00/\x01 are internal markers
    out, pos = [], 0
    for m in FENCE.finditer(text):
        out.append(_clean_prose(text[pos:m.start()]))
        out.append("\x01" + m.group(0).strip("\n") + "\x01")
        pos = m.end()
    out.append(_clean_prose(text[pos:]))
    return re.sub(r"\n{3,}", "\n\n", "".join(out)).strip()


def _blocks(cleaned):
    """Yield ('h', level, title) | ('code', text) | ('p', text)."""
    for i, seg in enumerate(cleaned.split("\x01")):
        if i % 2 == 1:
            if len(seg) > CODE_MAX:     # truncate at a line boundary and close the fence so it never swallows what follows
                fence = re.match(r"[ \t]{0,3}(```+|~~~+)", seg).group(1)
                seg = seg[:CODE_MAX].rsplit("\n", 1)[0] + "\n…\n" + fence
            yield ("code", seg)
            continue
        para = []
        for line in seg.split("\n"):
            h = HEADING.match(line)
            if h:
                if para:
                    yield ("p", "\n".join(para).strip()); para = []
                yield ("h", len(h.group(1)), h.group(2).strip())
            elif not line.strip():
                if para:
                    yield ("p", "\n".join(para).strip()); para = []
            else:
                para.append(line)
        if para:
            yield ("p", "\n".join(para).strip())


def kind_of(path_headings, fname="", skip_title=False):
    """Classify a section by its heading path. The document title (a lone H1) is never classified,
    so a plugin called 'Contribution Graph' or 'Vimrc Support' keeps its whole README."""
    if fname:
        stem = os.path.splitext(os.path.basename(fname))[0]
        for name, rx in FILE_KIND:
            if rx.search(stem):
                return name

    def match(h):
        if len(h.split()) > 5:
            return None                 # long headings are prose, not boilerplate section names
        for name, rx in CATS:
            if rx.search(h):
                if name == "install" and MIXED.search(h):
                    continue            # "Installation and usage" still describes the plugin
                return name
        return None

    if not path_headings:
        return "content"
    if skip_title:
        if fname:                       # a docs/wiki file's own title may name its kind ("Contributing", "0.8.274")
            kt = match(path_headings[0])
            if kt in INHERIT:
                return kt
        path_headings = path_headings[1:]   # README titles are never classified ('Vimrc Support', 'Contribution Graph')
        if not path_headings:
            return "content"
    k = match(path_headings[-1])
    if k:
        return k
    for h in reversed(path_headings[:-1]):   # nearest excluded ancestor wins
        k = match(h)
        if k in INHERIT:
            return k
    return "content"


def chunk_doc(text, fname=""):
    """-> list of dict(heading, body, kind, code_only). Fenced code is never split."""
    stack, sections = [], []          # sections: [(heading_path, [blocks])]
    cur = []
    allb = list(_blocks(clean(text)))
    h1 = [b for b in allb if b[0] == "h" and b[1] == 1]
    first_h = next((b for b in allb if b[0] == "h"), None)
    skip_title = len(h1) == 1 and first_h is h1[0]      # one H1 that opens the document = its title
    for b in allb:
        if b[0] == "h":
            if cur:
                sections.append((list(stack), cur)); cur = []
            stack = stack[: b[1] - 1] + [b[2][:80]]
        else:
            cur.append(b)
    if cur:
        sections.append((list(stack), cur))
    out = []
    for path, blks in sections:
        kind = kind_of(path, fname, skip_title)
        head = " > ".join(path)
        acc, accn, codechars = [], 0, 0

        def flush():
            nonlocal acc, accn, codechars
            if acc:
                body = "\n\n".join(acc)
                out.append({"heading": head, "body": body, "kind": kind, "code_only": codechars > 0.8 * len(body)})
            acc, accn, codechars = [], 0, 0

        for typ, t in blks:
            if accn and accn + len(t) + 2 > TARGET:
                flush()
            if typ == "p" and len(t) > TARGET * 1.6:        # oversize paragraph: split on sentence-ish breaks
                parts, buf = [], ""
                for s in re.split(r"(?<=[.!?])\s+|\n", t):
                    if buf and len(buf) + len(s) + 1 > TARGET:
                        parts.append(buf); buf = s
                    else:
                        buf = f"{buf} {s}".strip()
                if buf:
                    parts.append(buf)
                for p in parts:
                    if accn and accn + len(p) + 2 > TARGET:
                        flush()
                    acc.append(p); accn += len(p) + 2
                continue
            acc.append(t); accn += len(t) + 2
            if typ == "code":
                codechars += len(t)
        flush()
    merged = []
    for c in out:                       # fold small chunks into the previous one of the same section
        if merged and len(c["body"]) < MINC and merged[-1]["heading"] == c["heading"] and merged[-1]["kind"] == c["kind"]:
            merged[-1]["body"] += "\n\n" + c["body"]
        else:
            merged.append(c)
    return merged


EN_STOP = frozenset("""the and of to a in is it for that with on as this you are be by or can your if from will not an at have
all use when which we they but so one more also any each into then there these their its has was were do does how
should would could may just only other than them what who where""".split())
WORD = re.compile(r"[A-Za-z']+")


OTHER_STOP = {   # function words that are NOT also common English words
    "de": "der die das und ist nicht ein eine mit von zu auf für den dem des sich auch wie oder wenn werden wird sind sie wir ich bei nach über aus noch nur kann können".split(),
    "fr": "le la les et des est pas pour dans une un que qui avec sur sont vous nous ce cette ces au aux du ne plus mais ou où être avoir fait".split(),
    "es": "el los las y es que en un una por con para del se como más pero su sus esta este esto son hay puede también muy".split(),
    "pt": "os as não uma com para por que em do da dos das é são mais como você nos pelo pela também já isso esta este".split(),
    "it": "il gli le è non per con una che sono della dei nel nella delle lo gli anche più come questo questa può".split(),
    "nl": "de het een en van op dat niet voor met zijn ook als maar naar worden wordt kan je jij wij".split(),
}
OTHER_STOP = {k: frozenset(v) for k, v in OTHER_STOP.items()}
LOCALES = ("de|fr|es|pt|pt[-_]br|pt[-_]pt|it|nl|ru|uk|pl|tr|ja|jp|ko|kr|zh|zh[-_](?:cn|tw|hk|hans|hant)|cn|ar|hi|vi|th|cs|sv|da|fi|hu|ro|el|he|fa")
LOCALE_FILE = re.compile(rf"(?:[._\-]|^)({LOCALES})\.(?:md|mdx|txt|rst)$", re.I)
LOCALE_DIR = re.compile(rf"(?:^|/)({LOCALES}|ja-jp|zh-cn|zh-tw|ko-kr|pt-br|es-es|fr-fr|de-de)/", re.I)


def lang_info(text):
    """-> dict(nl=non-Latin share of letters, en=English stopword rate, other=(lang, rate) best non-English rate, n=latin words)."""
    prose = re.sub(r"\x01.*?\x01", " ", clean(text), flags=re.S)
    prose = re.sub(r"`[^`\n]+`", " ", prose)
    letters = nonlatin = 0
    for ch in prose:
        if ch.isalpha():
            letters += 1
            o = ord(ch)
            if not (o < 0x250 or 0x1E00 <= o <= 0x1EFF):
                nonlatin += 1
    words = [w.lower() for w in re.findall(r"[^\W\d_]+", prose)]
    n = len(words)
    en = sum(w in EN_STOP for w in words) / n if n else 0.0
    best = max(((lg, sum(w in s for w in words) / n) for lg, s in OTHER_STOP.items()), key=lambda x: x[1]) if n else ("", 0.0)
    return {"nl": nonlatin / letters if letters else 0.0, "en": en, "other": best, "n": n}


def lang_drop(text, source, rel=""):
    """Reason to exclude a whole file by language, else None.
    README: >80% non-Latin letters. Docs/wiki: not English (CJK/Cyrillic/etc, another Latin language, or a locale-named twin)."""
    li = lang_info(text)
    if li["nl"] > 0.8:                  # any source: mostly non-Latin script. Bilingual pages below 80% are kept whole.
        return "non-latin"
    if source == "readme" or li["nl"] > 0.3:
        return None                     # READMEs only get the 80% rule; mixed-script docs are never dropped for language
    lg, orate = li["other"]
    marker = bool(LOCALE_FILE.search(os.path.basename(rel)) or LOCALE_DIR.search("/" + rel))
    if li["n"] >= 40 and orate >= 0.06 and orate > 1.5 * li["en"]:
        return "non-english"            # written in German/French/Spanish/Portuguese/Italian/Dutch
    if marker and li["en"] < 0.12:
        return "non-english"            # locale-named twin (e.g. README.de.md) of Latin-script text
    return None


def embed_text(pid, chunk):
    head = chunk["heading"] or ""
    return f"{pid}: {head}\n{chunk['body']}" if head else f"{pid}\n{chunk['body']}"


def norm_hash(s):
    return hashlib.md5(re.sub(r"\s+", " ", s).strip().lower().encode()).hexdigest()


def _safe(s):
    """Same folder-name mapping as common.safe_name (kept here so this file stays standalone)."""
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", s).strip(" .") or "_"


def corpus_files(root, only=None):
    """Yield (pid, kind, path, filename). `only`: optional set of plugin folder names to restrict to."""
    for d, dn, fs in os.walk(root):
        rel = os.path.relpath(d, root).replace("\\", "/").split("/")
        if only is not None and len(rel) == 1 and rel[0] != ".":   # inside a shard folder: prune other plugins
            dn[:] = [x for x in dn if x in only]
        if len(rel) < 2:
            continue
        pid, sub = rel[1], "/".join(rel[2:])
        for f in fs:
            if not f.lower().endswith((".md", ".mdx", ".txt", ".rst")):
                continue
            readme = f.endswith(" - README.md") and len(rel) == 2
            kind = "readme" if readme else "wiki" if sub.startswith("wiki") else \
                "docs" if sub.startswith(("docs", "doc", "documentation")) else None
            if kind:
                yield pid, kind, os.path.join(d, f), f


def _stats(root):
    raw = cleaned = 0
    rows = []                           # (pid, kind, length, hash)
    for pid, src, path, fname in corpus_files(root):
        t = open(path, encoding="utf-8", errors="ignore").read(400_000)
        raw += len(t); cleaned += len(clean(t))
        for c in chunk_doc(t, fname if src != "readme" else ""):
            rows.append((pid, c["kind"], len(c["body"]), norm_hash(c["body"]), c["code_only"]))
    print(f"raw {raw/1e6:.0f} MB -> cleaned {cleaned/1e6:.0f} MB ({100*cleaned/raw:.0f}%)")
    print(f"chunks produced {len(rows):,}  (was 651,163 with the old chunker)")
    by = collections.Counter(r[1] for r in rows)
    for k, n in by.most_common():
        print(f"  {k:13s} {n:>8,}  {100*n/len(rows):4.1f}%")
    keep = [r for r in rows if r[1] in KEEP_KINDS]
    print(f"after dropping non-content kinds: {len(keep):,}")
    keep = [r for r in keep if r[2] >= MIN_KEEP]
    print(f"after dropping < {MIN_KEEP} chars: {len(keep):,}")
    plugins_per_hash = collections.defaultdict(set)
    for r in keep:
        plugins_per_hash[r[3]].add(r[0])
    boiler = {h for h, s in plugins_per_hash.items() if len(s) >= 3}
    keep = [r for r in keep if r[3] not in boiler]
    print(f"after dropping boilerplate seen in >=3 plugins ({len(boiler):,} texts): {len(keep):,}")
    seen, uniq = set(), []
    for r in keep:
        if r[3] not in seen:
            seen.add(r[3]); uniq.append(r)
    print(f"after exact de-dup: {len(uniq):,}  avg {sum(r[2] for r in uniq)/len(uniq):.0f} chars  code-only {sum(r[4] for r in uniq):,}")
    per = collections.Counter(r[0] for r in uniq)
    for cap in (300, 500, 1000):
        print(f"  per-plugin cap {cap}: removes {sum(max(0, n - cap) for n in per.values()):,} more  (plugins over cap: {sum(1 for n in per.values() if n > cap)})")
    print("  biggest plugins now:", per.most_common(6))


_FILE_ORDER = {"readme": 0, "wiki": 1, "docs": 2}


def _read(path):
    return open(path, encoding="utf-8", errors="ignore").read(400_000)


def _records(root, pid, src, path, fname, boiler, seen, per_plugin, cap):
    """Chunk records + page record for one file. Mutates `seen` and `per_plugin` (cross-file duplicate/cap state)."""
    t = _read(path)
    rel = os.path.relpath(path, os.path.join(root, os.path.relpath(path, root).split(os.sep)[0], pid)).replace("\\", "/")
    chunks = chunk_doc(t, fname if src != "readme" else "")
    lang = lang_drop(t, src, rel)
    ids, title, outline, out = [], "", [], []
    for i, c in enumerate(chunks):
        h = c["heading"]
        if h and h not in outline:
            outline.append(h)
        if not title and h:
            title = h.split(" > ")[0]
        cid = f"{pid}/{rel}#{i}"
        hh = norm_hash(c["body"])
        drop = None
        if lang:
            drop = lang
        elif c["kind"] not in KEEP_KINDS:
            drop = c["kind"]
        elif len(c["body"]) < MIN_KEEP:
            drop = "short"
        elif hh in boiler:
            drop = "boilerplate"
        elif hh in seen:
            drop = "duplicate"
        elif cap and src != "readme" and per_plugin[pid] >= cap:
            drop = "cap"
        if drop is None:
            seen.add(hh); per_plugin[pid] += 1
        ids.append(cid)
        out.append({"id": cid, "plugin": pid, "source": src, "path": rel, "n": i,
                    "heading": h.split(" > ") if h else [], "kind": c["kind"],
                    "code_only": c["code_only"], "keep": drop is None, "drop": drop,
                    "text": c["body"], "embed": embed_text(pid, c), "hash": hh})
    page = {"plugin": pid, "source": src, "path": rel, "title": title, "outline": outline, "chars": len(t), "chunks": ids}
    return out, page


def boilerplate_hashes(files):
    """Texts that appear in >= 3 different plugins (templates, licence stubs, copied boilerplate)."""
    plugins = collections.defaultdict(set)
    for pid, src, path, fname in files:
        for c in chunk_doc(_read(path), fname if src != "readme" else ""):
            if c["kind"] in KEEP_KINDS and len(c["body"]) >= MIN_KEEP:
                plugins[norm_hash(c["body"])].add(pid)
    return {h for h, s in plugins.items() if len(s) >= 3}


def emit(root, outdir, cap=0):
    """Write pages.jsonl + chunks.jsonl (+ boilerplate.json). Every chunk is kept in the file; `keep`/`drop` say whether it is indexed."""
    import json
    os.makedirs(outdir, exist_ok=True)
    files = sorted(corpus_files(root), key=lambda f: (f[0], _FILE_ORDER[f[1]], f[2]))
    boiler = boilerplate_hashes(files)          # pass 1: which texts are shared by >= 3 plugins
    seen, per_plugin, n_chunks, n_keep, drops = set(), collections.Counter(), 0, 0, collections.Counter()
    with open(os.path.join(outdir, "chunks.jsonl"), "w", encoding="utf-8", newline="\n") as fc, \
         open(os.path.join(outdir, "pages.jsonl"), "w", encoding="utf-8", newline="\n") as fp:
        for pid, src, path, fname in files:
            recs, page = _records(root, pid, src, path, fname, boiler, seen, per_plugin, cap)
            for r in recs:
                n_chunks += 1
                if r["keep"]:
                    n_keep += 1
                else:
                    drops[r["drop"]] += 1
                fc.write(json.dumps(r, ensure_ascii=False) + "\n")
            fp.write(json.dumps(page, ensure_ascii=False) + "\n")
    with open(os.path.join(outdir, "boilerplate.json"), "w", encoding="utf-8", newline="\n") as f:
        json.dump(sorted(boiler), f)
    print(f"chunks {n_chunks:,}  kept {n_keep:,}  dropped {dict(drops)}  boilerplate texts {len(boiler):,}")


def emit_plugins(root, outdir, ids, boiler, cap=0):
    """Incremental variant: chunk only `ids`, one <pid>.chunks.jsonl + <pid>.pages.jsonl each (empty if the plugin has no text).

    Cross-plugin rules need the whole catalog, so here `boiler` is the stored hash set from the last full run and the
    duplicate rule only sees the plugin's own files (a text copied between two plugins is not detected until the next full run).
    """
    import json
    os.makedirs(outdir, exist_ok=True)
    want = {_safe(i): i for i in ids}
    by_pid = collections.defaultdict(list)
    for f in corpus_files(root, only=set(want)):
        by_pid[f[0]].append(f)
    stats = collections.Counter()
    for sid, pid in sorted(want.items()):
        seen, per_plugin = set(), collections.Counter()
        recs, pages = [], []
        for pid_, src, path, fname in sorted(by_pid.get(sid, []), key=lambda f: (_FILE_ORDER[f[1]], f[2])):
            r, p = _records(root, pid_, src, path, fname, boiler, seen, per_plugin, cap)
            recs += r
            pages.append(p)
        with open(os.path.join(outdir, sid + ".chunks.jsonl"), "w", encoding="utf-8", newline="\n") as fc:
            fc.write("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in recs))
        with open(os.path.join(outdir, sid + ".pages.jsonl"), "w", encoding="utf-8", newline="\n") as fp:
            fp.write("".join(json.dumps(p, ensure_ascii=False) + "\n" for p in pages))
        stats["plugins"] += 1
        stats["chunks"] += len(recs)
        stats["kept"] += sum(r["keep"] for r in recs)
        stats["empty"] += not recs
    print(f"plugins {stats['plugins']}  chunks {stats['chunks']:,}  kept {stats['kept']:,}  with no text {stats['empty']}")


if __name__ == "__main__":
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "plugins")
    if "--root" in sys.argv:
        root = sys.argv[sys.argv.index("--root") + 1]
    if "--lang-report" in sys.argv:       # how many files each language rule would drop, with samples of each
        import random
        random.seed(2)
        cnt, samples = collections.Counter(), collections.defaultdict(list)
        for pid, src, path, fname in corpus_files(root):
            t = open(path, encoding="utf-8", errors="ignore").read(60_000)
            rel = os.path.relpath(path, os.path.join(root, os.path.relpath(path, root).split(os.sep)[0], pid)).replace("\\", "/")
            r = lang_drop(t, src, rel)
            cnt[(src, r)] += 1
            if r:
                samples[(src, r)].append((pid, rel, lang_info(t)))
        for k in sorted(cnt, key=str):
            print(f"{k[0]:7s} {str(k[1]):12s} {cnt[k]:>7,}")
        for k, v in samples.items():
            print(f"\n## {k}")
            for pid, rel, li in random.sample(v, min(6, len(v))):
                print(f"  {pid[:16]}/{rel[:34]:34s} nl {li['nl']:.2f} en {li['en']:.2f} other {li['other'][0]} {li['other'][1]:.2f}")
    elif "--emit-plugins" in sys.argv:    # incremental: --emit-plugins DIR --ids a,b --boilerplate boilerplate.json
        import json
        arg = lambda k: sys.argv[sys.argv.index(k) + 1] if k in sys.argv else None
        if not arg("--ids") or not arg("--boilerplate"):
            sys.exit("--emit-plugins needs --ids and --boilerplate (hash list written by a full --emit run)")
        emit_plugins(root, arg("--emit-plugins"), [i for i in arg("--ids").split(",") if i],
                     set(json.load(open(arg("--boilerplate"), encoding="utf-8"))), int(arg("--cap") or 0))
    elif "--emit" in sys.argv:
        cap = int(sys.argv[sys.argv.index("--cap") + 1]) if "--cap" in sys.argv else 0
        emit(root, sys.argv[sys.argv.index("--emit") + 1], cap)
    elif "--stats" in sys.argv:
        _stats(root)
    elif "--sample" in sys.argv:
        p = sys.argv[sys.argv.index("--sample") + 1]
        t = open(p, encoding="utf-8", errors="ignore").read()
        print("--- BEFORE", len(t)); print(t[:1500]); print("--- AFTER", len(clean(t))); print(clean(t)[:1500])
