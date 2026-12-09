"""Build eval/queries.jsonl: natural-language 'which plugin does X' queries with hand-labelled relevant plugin ids.
Labels were chosen from the merged profile cards (summary/features), conservatively: an id is listed only if its
card clearly does what the query asks. Several ids per query where more than one plugin legitimately fits.
Run: python build_queries.py   (validates every id against data/profiles/merged.jsonl)"""
import json, os, sys

Q = [
 # (query, [relevant plugin ids], type)
 ("I want a kanban board for managing my tasks", ["obsidian-kanban", "card-board", "tasknotes", "project-manager", "operon"], "topic"),
 ("show my Google Calendar events inside Obsidian", ["google-calendar", "full-calendar-remastered"], "topic"),
 ("sync events written in my notes to a CalDAV calendar", ["magic-calendar", "full-calendar-remastered"], "topic"),
 ("insert mermaid diagram syntax without remembering it", ["mermaid-tools", "mehrmaid"], "topic"),
 ("edit draw.io flowcharts inside a note", ["drawio-obsidian", "obsidian-diagrams-net"], "topic"),
 ("hand drawn sketches and whiteboard", ["obsidian-excalidraw-plugin", "excalidraw-cn", "ink"], "topic"),
 ("chat with my notes using a model running on my own computer", ["ollama", "smart-composer", "chatgpt-md", "bmo-chatbot"], "topic"),
 ("suggest notes that are similar in meaning to what I'm writing", ["smart-connections", "smart-lookup"], "topic"),
 ("review flashcards with spaced repetition", ["obsidian-spaced-repetition", "flashcards-obsidian", "aosr"], "topic"),
 ("automatically back up my vault to GitHub", ["obsidian-git", "github-gitless-sync", "git-obsi-sync"], "topic"),
 ("weekly and monthly notes as well as daily notes", ["periodic-notes", "calendar", "journals"], "topic"),
 ("query my notes like a database with filters and tables", ["dataview", "datacore"], "topic"),
 ("templates with variables and scripting", ["templater-obsidian", "quickadd"], "topic"),
 ("turn my markdown into a slide presentation", ["obsidian-advanced-slides", "advanced-canvas"], "topic"),
 ("highlight and annotate PDFs", ["pdf-plus", "obsidian-extract-pdf-highlights"], "topic"),
 ("export a note to Word or PDF", ["obsidian-pandoc", "better-export-pdf"], "topic"),
 ("publish my vault as a website", ["webpage-html-export", "share-note"], "topic"),
 ("cite papers from my Zotero library", ["obsidian-zotero-desktop-connector", "obsidian-citation-plugin", "zotero-link", "obsidian-pandoc-reference-list"], "topic"),
 ("check my grammar and spelling as I type", ["obsidian-languagetool-plugin", "languagetool", "obsidian-orthography", "antidote-grammar-checker-integration"], "topic"),
 ("add more buttons to the editing toolbar on my phone", ["double-row-toolbar", "mobile", "cmdr"], "topic"),
 ("set a daily word count goal for writing", ["writing-goals", "keep-the-rhythm", "obsidian-daily-stats"], "topic"),
 ("pomodoro timer in the status bar", ["obsidian-statusbar-pomo", "pomodoro-timer", "obsidian-pomodoro-plugin"], "topic"),
 ("track my daily habits and streaks", ["habit-tracker-21", "obsidian-tracker", "heatmap-calendar"], "topic"),
 ("turn a note into an interactive mind map", ["obsidian-mind-map", "obsidian-enhancing-mindmap", "canvas-mindmap", "mindmap", "mxmind", "lovely-mindmap"], "topic"),
 ("put my notes on a map with pins", ["obsidian-leaflet-plugin", "obsidian-map-view", "maps"], "topic"),
 ("sync my tasks with Todoist", ["todoist-sync-plugin", "ultimate-todoist-sync", "todoist-text", "obsidian-todoist-link"], "topic"),
 ("rename pasted images automatically", ["obsidian-paste-image-rename", "obsidian-custom-attachment-location"], "topic"),
 ("delete images that no note uses any more", ["oz-clear-unused-images"], "topic"),
 ("click a folder and open a note describing it", ["folder-notes", "folder-note-plugin"], "topic"),
 ("rename or merge tags across the whole vault", ["tag-wrangler", "tag-group-manager"], "topic"),
 ("change theme colours and CSS variables from a settings screen", ["obsidian-style-settings", "obsidian-minimal-settings"], "topic"),
 ("edit markdown tables like a spreadsheet", ["table-editor-obsidian", "markdown-table-editor"], "topic"),
 ("import my Kindle highlights", ["obsidian-kindle-plugin", "readwise-official", "kindle-html-importer"], "topic"),
 ("turn an audio recording into text", ["obsidian-transcription", "whisper"], "topic"),
 ("draw a timeline or gantt chart from notes", ["markwhen", "obsidian-timeline", "project-manager"], "topic"),
 ("protect a note with a password", ["meld-encrypt", "password-protection"], "topic"),
 ("keep the file name and the first heading identical", ["obsidian-filename-heading-sync"], "topic"),
 ("translate selected text into another language", ["translate", "deepl", "language-translator"], "topic"),
 ("run Python code blocks inside a note", ["execute-code"], "topic"),
 ("keep the line I'm typing in the middle of the screen", ["cm-typewriter-scroll-obsidian"], "topic"),
 ("load a vimrc file for vim keybindings", ["obsidian-vimrc-support"], "topic"),
 ("D&D monster stat blocks and initiative tracking", ["obsidian-5e-statblocks", "initiative-tracker", "13th-age-statblocks"], "topic"),
 ("recipe cards for cooking", ["recipe-view", "cooklang-viewer-and-editor", "tmayoff-meals"], "topic"),
 ("suggest Bible verses when I type a reference", ["obsidian-bible-reference", "scripture-linker", "bible-sidecar"], "topic"),
 ("render sheet music from text", ["music-code-blocks", "lilypond"], "topic"),
 ("show a chess board from a game record", ["chesser-obsidian"], "topic"),
 ("save web articles to read later as markdown", ["obsidian-read-it-later", "obsidian-omnivore"], "topic"),
 ("tasks with due dates and recurring schedules", ["obsidian-tasks-plugin", "tasknotes", "operon"], "topic"),
 ("see notes that are two links away from this one", ["2hop-links-plus", "obsidian-2hop-links-plugin"], "topic"),
 ("roll dice inside my notes", ["obsidian-dice-roller", "solo-rpg-toolkit"], "topic"),
 # problem-phrased / vague: the user states a pain, not a feature
 ("my vault is messy and notes end up in the wrong folder", ["auto-note-mover"], "problem"),
 ("I can't find notes that nothing links to", ["find-unlinked-files"], "problem"),
 ("the interface is cluttered and I can't concentrate", ["obsidian-hider", "obsidian-focus-mode", "obsidian-prozen"], "problem"),
]

here = os.path.dirname(os.path.abspath(__file__))
cards = {json.loads(l)["id"] for l in open(os.path.join(here, "..", "..", "data", "profiles", "merged.jsonl"), encoding="utf-8")}
bad = [(q, i) for q, ids, _ in Q for i in ids if i not in cards]
if bad:
    sys.exit(f"unknown ids: {bad}")
with open(os.path.join(here, "queries.jsonl"), "w", encoding="utf-8", newline="\n") as f:
    for n, (q, ids, t) in enumerate(Q, 1):
        f.write(json.dumps({"qid": f"q{n:02d}", "query": q, "relevant": ids, "type": t}, ensure_ascii=False) + "\n")
print(f"{len(Q)} queries, {sum(len(i) for _, i, _ in Q)} labels, all ids exist in merged cards")
