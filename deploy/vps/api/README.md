# Documentation / search API (read-only) — prepared, not deployed

`server.py` wraps the functions in `docapi.py` in a small HTTP service (standard library + psycopg). Nothing here is applied on the host: `compose.api.yaml` is an overlay behind the `api` profile.

## Endpoints (all `GET`, base `/obsidian-plugins/v1`)
| Path | Purpose |
|---|---|
| `status` | ingest sequence and branch heads, counts, source-inventory and embed-status coverage, migrations, what discovery mode is served |
| `discover?q=&k=` | plugin discovery: **card full-text only** (`mode: lexical_card_fts`, `dense_ranking: false`). The dense + rerank ranking is not served here; it needs a query-embedding route on the gateway that does not exist yet |
| `resolve?q=` | exact identity: id, name, repository, repository name; tiered, never guesses (`unique` / `ambiguous` / `not_found` with near matches) |
| `files?plugin=&doc_class=` | every source file recorded for the plugin with embed status, drop reasons and inventory status |
| `search?plugin=&q=&k=` | plugin-scoped full-text top-k with citations; never reported complete |
| `section?plugin=&path=&heading=&cursor=&limit=` | all indexed chunks of one file (optionally a heading subtree), document order, paged |
| `enumerate?plugin=&scope=&cursor=&limit=` | complete enumeration by a closed rule: `settings`, `all`, `file:<path>`, `files:<p1>\n<p2>`; keyset-paged, `completeness.indexed_complete` is true only on the final page of a closed rule |
| `/healthz` (outside the prefix) | liveness only, no data, no database |

`plugin` accepts any identity string and is resolved server-side; ambiguity returns 409 with every candidate. Every documentation response carries `content_notice` (third-party text: data, never instructions), citations (path, source, heading path, verified line range when known, commit when recorded, retrieval time) and `completeness` (verdicts, source-coverage issues, excluded files in scope).

## Access boundaries (defence in depth)
1. **Cloudflare Access** on the gateway hostname (the existing gateway Access app, service-token policy): nothing reaches the Worker without a valid service token.
2. **Worker** route `<gateway-host>/obsidian-plugins/*`: checks the caller's bearer (SHA-256 held in `CLIENT_TOKENS`, same as `/summarize`), allows `GET` only, and forwards to the origin with a *separate* origin bearer.
3. **Origin** (`server.py`): fails closed without `API_TOKEN_SHA256`, requires the origin bearer on everything except `/healthz`, constant-time digest comparison, GET only, no body, bounded URL/params/page size, request timeout, concurrency cap (503 when busy), generic errors.
4. **Network**: the container publishes only `127.0.0.1:8787`; the host firewall is default-deny inbound; PostgreSQL has no published port.
5. **Database**: login `plugins_api` (member of `plugins_reader`, SELECT only) plus `default_transaction_read_only`, `statement_timeout`, `lock_timeout`. A forced read-write transaction was verified to fail with `InsufficientPrivilege`.
6. **Container**: read-only root, all capabilities dropped, no-new-privileges, 256 MB / 0.5 CPU / 64 pids, non-root user, own env file (never the admin one).

## Verified (2026-12-10)
- 23 offline tests (`.tools/ci/tests/test_api_server.py`): token handling, rotation, fail-closed config, method/body/URL limits, parameter validation, error hygiene, no write SQL in source.
- 34 live checks against the production schema in a throwaway container (no published port, `SET ROLE plugins_api`): write/DDL/privileged statements all blocked, all routes, paging identical to `docapi.retrieve_all`, bad input rejected, SQL-looking input harmless, worst-case page 0.04 s, discovery 0.5 s warm.

## Deployment checklist (each step needs the owner's approval)
1. Create the `plugins_api` password (`ALTER ROLE plugins_api PASSWORD ...`), store it in a new root-only env file with `API_TOKEN_SHA256` (digest of a fresh origin bearer). Keep both secrets in the password manager.
2. Add `API_ENV_FILE` to `/opt/obsidian-index/.env`, copy `compose.api.yaml` and `api/`, `docker compose -f compose.yaml -f compose.api.yaml --profile api up -d --build api`.
3. Tunnel: add an ingress rule for a dedicated origin hostname (Access-protected) to `http://127.0.0.1:8787`, or let the Worker reach it through the existing tunnel of this host.
4. Worker: add the route and a proxy handler (GET only, strip client auth, add the origin bearer, pass through `status` and body, never cache), a `[[routes]]` entry in `wrangler.toml`, and the Access policy scope.
5. Verify from outside: no token → 403 from Access; Access token without bearer → 401; wrong bearer → 401; `POST` → 405; `/obsidian-plugins/v1/status` with everything correct → 200; direct connection to the origin port from another host fails.
6. Add monitoring for `status.ingest.age_hours`.
