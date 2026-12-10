# Part 3: provenance and documentation metadata, validation report

Status: validated on a scratch schema (`mig_test`, now dropped) inside the production DB. **Production tables are unchanged.**
Embeddings (455,424) and the HNSW index were never touched. The discovery ranking code was not changed.

## What was built
| Piece | File |
|---|---|
| Migration up / down (idempotent, transactional, additive) | `deploy/vps/migrations/0002_provenance.{up,down}.sql` |
| Inventory builder (metadata only: paths, drop reasons, hashes, lines) | `.tools/ci/build_inventory.py`, `.tools/ci/provenance.py` |
| Backfill / ingest writer, `--provenance-only` mode | `deploy/vps/ingest/provstore.py`, `ingest.py` |
| Docs commit capture | `.tools/download_docs.py` (not yet run for real) |
| Retrieval API (read-only) | `deploy/vps/api/docapi.py` |

New tables: `plugin_alias`, `plugin_source`, `doc_files`, `chunk_source`, `excluded_chunks`, `schema_migrations`; view `doc_chunks`.
Source preservation is separate from embedding eligibility: excluded files are inventoried (`doc_files.embed_status = excluded`, with reasons) but nothing is embedded or published as text.

## Pre-production checks
| Check | Result |
|---|---|
| Path alignment, full corpus | 444,559 / 444,559 chunks aligned positionally and by hash, 11,159 / 11,159 plugins |
| Ambiguous or unmatched chunks | 0 and 0 (duplicate-text chunks: 0) |
| Cards-only plugins (no chunk file) | 93, expected |
| Dry-run backfill | 47,022 files, 444,559 chunk links, 155,572 excluded chunks recorded |
| Idempotence | up, backfill, up, backfill: file_id-free checksums identical |
| Rollback | down restores the catalog and the chunks/plugins fingerprints exactly; rebuild after down reproduces the first build |
| Discovery unchanged | baseline fingerprint (53 queries x 4 lists, top 100) `d6aa3cb4...8125` captured; **re-check after production apply is still required** (no production change yet) |

## Known limits (reported by the API, not hidden)
- Inventory status is `unverified` for 156 plugins (local source differs from the ingested seed, e.g. TaskNotes: 3 chunks) and absent for 27. Line ranges are only emitted when the chunk hash matches.
- Line ranges verified for ~75% of chunks; flattened tables and HTML chunks keep heading line only.
- `docs_commit` is NULL for existing plugins; `retrieved_at` is a file-mtime proxy (`retrieved_basis = file_mtime`).
- Invisible to the inventory: files skipped at download (cap 300 files / 1 MB), docs outside `docsDir`. 11 plugins are at the file cap, 15 files truncated at 400k chars.

## API evaluation (scratch schema, 205 requests)
| Set | Result |
|---|---|
| A: 9 enumerate-all questions (gold = bold labels) | recall 1.0 on 8; TaskNotes 0.983 (116 labels; the miss is in the 3 unverified-source chunks) |
| A: file-scoped enumerations (Appearance, Properties) | recall 1.0 |
| A: 5 "no documentation" questions (fake option + 4 plugins without settings docs) | 5/5 `not_documented`, none answered from unrelated text |
| B1: 12 independent plugins, heading-structure gold (different cue than the API rule) | recall 1.0 on all 12 (path-scoped heading match) |
| B3: identity (25 names, 15 ids, 15 case/punct variants, 15 ambiguous, 4 fake) | 74/74; 12 ambiguous names resolved by tier with alternatives listed, 3 reported ambiguous |
| B4: README-only plugins | no settings docs reported as `not_documented`; present ones `indexed_complete`; README-only note shown |
| B5: settings files dropped in hygiene (10 plugins) | all dropped files listed in `excluded_in_scope`/`user_docs_excluded_elsewhere`; verdict `excluded_in_hygiene` |
| B6: implementation questions | 5/5 flagged `implementation_unverifiable` |
| B7: reconstruction of 50 random files | 50/50 chunk sequences equal the inventory's kept chunks (sha256, in order) |

Claim wording: `indexed_complete` means every indexed chunk matching the selection rule was returned. It never claims the plugin has no other options; the response says so.
Weaknesses found and fixed during evaluation: generic words ("configuration", plugin name tokens) were counted as missing terms; scope questions fell back to top-k; language-only exclusions were reported as hygiene loss.

## Production migration (2026-12-10) - all gates passed
| Gate | Result |
|---|---|
| Unit tests | `tests/test_provenance.py` 21/21; whole CI suite green. The tests found a real locator bug (cursor reused the previous chunk's last line); fixed, 87 of 441,758 ranges changed, inventory rebuilt |
| Backup | `pg_dump -Fc` 2,140,248,880 B, sha256 `0a42acb3...028c`, rc 0, in `/var/backups/obsidian-index/` (root, 0700). Restored (pre-data + data) into a throwaway DB: all 3 fingerprints equal production. HNSW definition present in the TOC. Restore DB dropped |
| Migration 0002 | applied in one transaction to `public`; ingest timer stopped meanwhile and re-enabled afterwards (next run 00:27 UTC) |
| Backfill | `--provenance-only`, 72 s, 11,252 plugins, 47,022 files, 444,559 chunk links, 155,572 excluded chunks |
| Chunk-to-file links | 444,559 of 444,559; 0 orphans; 0 unlinked chunks; 0 card rows linked; 0 per-plugin count mismatches |
| Embeddings | 455,424, same model; md5 over (model, hash, vec) identical before/after |
| chunks / plugins | row counts and content fingerprints identical before/after |
| HNSW | valid and ready, same size (1,243,619,328 B), plan still uses `embeddings_hnsw` |
| Discovery | 53 queries x 4 lists, 212 lists / 20,231 items: fingerprint `d6aa3cb4...8125` **identical** to baseline |
| Docs API on production schema | results identical to the scratch run (A 18 rows, B1 12/12 recall 1.0, B3 74/74, B5 10/10, B6 5/5, B7 50/50) |
| Recurring job | systemd unit run: "no change"; `--force` run: 0 plugins loaded, 0 provenance rewrites; provenance checksums identical before/after |
| Delta path | on a restored copy (4 plugins forced stale): reloaded through `load()`, provenance for them identical to production, 0 orphans, 0 unlinked, `sync_provenance` filled the rest. Not exercised against a real remote delta yet |
| Fresh-install initdb | throwaway pgvector container with `10-schema.sql` + `20-provenance.sql`: all tables/view created, plugins_reader granted, re-apply idempotent, down removes only the new objects, no log errors |
| Downloader commit capture | real clone of a public repo: captured sha equals `git ls-remote HEAD`; failed clone records nothing; fixed: a failed docs fetch now also clears a stale `docs_commit` |

DB grew 3.81 GB to 3.99 GB. Rollback paths kept: old image `obsidian-index-ingest:local-prev`, `ingest.prev-*` and `compose.yaml.prev-*` in `/opt/obsidian-index`, `migrations/0002_provenance.down.sql`, and the dump.
Inventory is deployed privately at `/opt/obsidian-index/inventory` (mounted read-only at `/inventory`); nothing was published to the `corpus` branch.

## Public inventory: exposure assessment (option 2, not published)
Scanned all 11,225 inventory files (46,529 file records):
- No local paths, hostnames, tokens or keys. Pattern hits for secrets: 0. Hits for my own identifiers: 0 (matches were the words "Outlook", "Scratchpad" and another user's repo owner in third-party headings).
- Everything in it is already public: repo names, file paths, wiki paths, commit shas, `pushedAt`. Paths from third-party repos are the main content (longest 169 characters).
- Third-party text appears only as short fragments: file titles and chunk headings, including headings of chunks excluded in hygiene. The excluded text itself is absent.
- `retrieved_at` is a file-mtime proxy from the build machine (reveals only when the local copy was fetched). Recommend relabelling or dropping it before publishing.
- `raw_sha256` lets anyone confirm a third-party file's content; harmless.
- Takedown: the builder now skips ids in `exclude.json` and repos with `exists: false` (0 such repos were in the inventory). It should also go through `publish_gate.py` (secret grep) before any push.
- Conclusion: low risk; publishable after (a) CI emits it, (b) the gate covers it, (c) the mtime field is dealt with. Left unpublished as instructed.

## Not done yet (needs your go-ahead)
1. (done, see above) production apply and validation.
2. Publish the inventory (metadata only, 61 MB tar / 58 MB gz) to the public `corpus` branch: extend `build_dataset.py`/`refresh.py` to emit it, add it to `publish_gate.py`, decide on `retrieved_at`.
3. Commit `deploy/` and `.tools/` changes (publish_check, gitleaks, actionlint first; no AI attribution).
4. Authenticated query endpoint for the API (must stay Access-protected); `docapi.py` is not deployed in the production image.
5. First real remote delta through the new ingest (the timer runs at 00:27 UTC); `docs_commit` stays NULL for existing plugins until their docs are re-fetched.
6. Repo `compose.yaml` and the host are reconciled (rendered config identical for `db`; `ingest` differs only by the `REPO_URL` variable that replaced a hard-coded URL). The initdb mount for a fresh install is the overlay `compose.fresh-install.yaml`. The read-only API is prepared in `deploy/vps/api/` and `compose.api.yaml`, not deployed (checklist in `api/README.md`).
