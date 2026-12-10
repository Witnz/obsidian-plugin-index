# Plugin documentation retrieval: does the current corpus and schema support it?

Scope: read-only inspection plus a separate evaluation. Production search is unchanged. No re-ingestion, no new embeddings (only 16 query embeddings).
Code: `.tools/eval/docqa/` (`docqa_eval.py`, `docqa_structure.py`, `questions.jsonl`). Outputs: this folder (`docqa_results.json`, `docqa_structure.json`, `fetch.json`, `sample160.json`).

## Verdict
The text, ordinals and heading paths in PostgreSQL are enough to **retrieve** and **assemble** documentation. They are **not enough to guarantee a complete or citable answer**. A targeted metadata addition is needed, and it needs no re-embedding (see below).

## The seven questions
| Question | Answer | Evidence |
|---|---|---|
| 1. Identify the plugin unambiguously? | **Partly.** The DB holds only `id` and `repo`; display names and aliases live in `repos.json`/`registry.json`. A tiered exact resolver (id, then name, then repo name) over the registry resolves 99.3% of 22,728 id/name lookups uniquely, 0.5% (107) are ambiguous, 0.2% (49) wrong or none. | `TaskNotes` resolves to `tasknotes`, but 11 `tasknotes-*` companion plugins exist and the alias `tasknotes` also reaches `taskquence` in a naive alias map. Ambiguous pairs need a clarification response, not a guess. |
| 2. Enumerate all indexed documentation files? | **No, not from the DB.** No path/file is stored. Inferring files from root-heading changes gives boundary precision 0.87 and recall 0.72 (160 random plugins). | The source path is fully recoverable: all 5,846 DB chunks of the 160 plugins align to a source path and in-file ordinal by ordered text match (100%). The DB `hash` is `sha256(text)`, so a backfill can join on the hash. |
| 3. Headings and section boundaries preserved? | **Yes.** 52 of 5,846 sampled chunks (0.9%) have no heading (15,551 of 444,559 over the whole index, 3.5%; cause not analysed). Ords are contiguous per plugin (3 plugins lack the card ord). | Heading paths are a text array-literal, so they need parsing. Sections spanning several chunks are contiguous in ord. |
| 4. Reconstruct complete sections? | **Yes for the indexed text.** Word coverage of cleaned source by kept chunks is 99.6% for TaskNotes settings pages and 87.6-99.5% for whole plugins. | Losses come from deliberate drops (changelog, boilerplate, short, non-Latin, duplicates). Tables are flattened to `Header: cell; ...` rows, which preserves meaning but not layout. |
| 5. Identify missing documentation? | **No, not from the DB.** | 38 of 238 settings-like files among the 1,500 most-installed plugins have zero indexed chunks (boilerplate dedupe 79 chunks, non-Latin language filter 264). Example: `obsidian-kanban` `docs/Settings/*.md`, one file per setting, dropped as shared boilerplate. Neither top-k nor exhaustive retrieval can see a file that was never indexed. The drop reasons exist only in hygiene output (`keep`/`drop`), not in the DB. |
| 6. Exact source references? | **Partly.** Repo + ordinal + heading path are available now; path + in-file chunk number are recoverable. | No commit SHA or branch is recorded (only a fetch/push timestamp), and there are no line offsets. A stable citation needs repo + path + heading anchor + fetch time; a permalink needs the commit. |
| 7. Distinguish exhaustive from partial? | **Only with a closed selection rule.** A top-k answer can never be certified complete. | See the table below. |

## Enumeration experiment ("What are all the configuration options for X?")
9 plugins, 105-option TaskNotes down to 15-option README-only plugins, plus 2 TaskNotes scope questions. Gold = explicitly enumerated option labels (bold bullet labels) in the source docs. G1 = those under a heading that says settings/options/configuration; G2 = G1 plus labels in files whose path says settings/config/option. Recall is measured over the labels present in the index.

| Strategy | Mean recall G1 | Mean recall G2 | Complete (G2 = 1.0) | Median returned |
|---|---|---|---|---|
| S1 hybrid top-5 chunks | 0.24 | 0.23 | 0/9 | 5 chunks, 4.4 KB |
| S2 hybrid top-20 chunks | 0.40 | 0.40 | 2/9 | 20 chunks, 17 KB |
| S3 top-5 plus adjacent (+/-2) | 0.39 | 0.37 | 2/9 | 22 chunks, 15 KB |
| S4 top-5 expanded to same-heading section | 0.38 | 0.37 | 2/9 | 15 chunks, 12 KB |
| S5 closed rule on DB columns (heading path says settings...) | 1.00 | 0.89 | 6/9 | 76 chunks, 48 KB |
| S6 closed rule plus path metadata (S5 plus whole settings files) | 1.00 | 1.00 | 9/9 | 76 chunks, 48 KB |

TaskNotes, full question: top-5 returns 17% of the 103 indexed options, top-20 23%; the heading rule returns 100% of G1 and 92% of G2 (141 chunks, 76 KB); the path rule 100% (236 chunks, 122 KB).
Scope questions (one settings page): top-20 reaches 0.84 on average and top-5 0.20; both closed rules reach 1.00, but the heading-only resolver is **ambiguous** for "task property settings" (two candidate sections) while the path resolver is unique.

Caveats: G1 and G2 favour the closed-rule strategies by construction (gold is defined from the same kinds of cues), so read the comparison as "top-k can never be complete, and a closed rule can be", not as a precision claim. 16 questions on 9 plugins; one rater (me) designed the gold; labels outside settings-like headings or files are not in the gold. Option labels only: descriptions, defaults and values were not scored.

## Missing documentation and unsupported questions
- Four plugins whose indexed docs never mention settings (README-only): the closed-rule strategies return 0 chunks and can report "no configuration documentation indexed"; every top-k strategy returns its 3-5 chunks as if they were an answer. Absence in the docs is not absence of options: these plugins may have undocumented settings.
- Fake option ("quantum flux capacitor" in TaskNotes): none of the three content terms occurs anywhere in the plugin's 1,125 chunks. A term-presence check abstains correctly; any retrieval strategy alone returns plausible-looking chunks.
- Index drift: 3 of 1,125 TaskNotes chunks differ from the current docs, and 2 of 105 gold labels are absent from the index. A source hash comparison is needed to flag stale text.

## Documented versus implementation-defined
Not decidable from this corpus. It holds documentation only, and the doc class is not marked: 21% of TaskNotes chunks (233 of 1,122) and 24% of Dynamic Views chunks (389 of 1,591) come from `development/` or release-note paths, mixed with user docs. Path metadata separates them cheaply. Implementation-defined options (in code but not in docs) would require ingesting the settings interface of the source, which the corpus does not do.

## What to add (not implemented, no re-embedding)
1. `plugins`: `name`, `aliases[]` (from the registry), for identity resolution.
2. `chunks`: `path`, `source` (readme/docs/wiki), `file_ord`, `doc_class` (user/dev/release). Backfill by joining `sha256(text)` against the hygiene output; 100% alignment on the sample.
3. New `doc_files(plugin_id, path, source, title, chars, chunks_total, chunks_indexed, drop_reasons jsonb, content_pushed_at)`, from hygiene `pages.jsonl`/`chunks.jsonl`, including files that produced no indexed chunks. This is what makes "missing documentation" detectable.
4. A citation field: `repo`, `path`, heading anchor, fetch timestamp (and commit SHA once the downloader records it).
5. Retrieval contract for known-plugin questions: resolve plugin, then choose between scoped top-k (fact questions) and closed-rule enumeration (all/list questions) by file and section, returning full files or sections with a paging cursor, a `complete` flag (true only for a closed rule with verified contiguous ords) and a list of excluded or dropped files.
6. Review the hygiene drops that matter for documentation questions: non-Latin pages (264 chunks in the settings sample alone) and the cross-plugin boilerplate rule that removes one-setting-per-file docs.
