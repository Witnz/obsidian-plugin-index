# Documentation / search API (read-only)

**State (2026-12-11):** running on the host through `compose.api.yaml`, published on `127.0.0.1:8787` only, logging in as `plugins_api` (connection limit 8). No gateway route, Access policy or Worker handler exists, so nothing outside the host can reach it. Secrets: `<secrets-dir>/obsidian-index-api.env` (DB password and the bearer's SHA-256) and `<secrets-dir>/obsidian-index-api.token` (the bearer), both root-only 0600; `API_ENV_FILE` in the project `.env` points at the first. The image is pinned (base by digest, `psycopg` 3.2.13 with hashes in `requirements.txt`).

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

## Verified
- 26 offline tests (`.tools/ci/tests/test_api_server.py`), also run inside the built image (read-only rootfs, no network, caps dropped).
- Local deployment validation (2026-12-11), 117 live checks, API started through `compose.api.yaml` on the host with loopback-only publish, a temporary role `plugins_api_test` (same grants as `plugins_api`, connection limit 5) and temporary credentials, all removed afterwards:
  - healthcheck: healthy, exits 0 from inside, fails when the service is unreachable, needs no database;
  - bearer auth: 8 malformed or wrong forms rejected, unknown paths need auth first;
  - methods: POST/PUT/DELETE/PATCH/OPTIONS/HEAD give 405, unknown verbs 501, all JSON with `no-store`;
  - bounds: URL > 4096, > 20 parameters, q > 500, repeated/negative/non-numeric/null-byte parameters, bad cursor/scope, request bodies (including chunked), oversized request line and header floods rejected; page size and `k` clamped; a stalled client is dropped after 15 s;
  - real database login with the dedicated credential, SELECT only on every table and view, no role attributes, wrong password and the admin login rejected, connection limit and statement timeout enforced, write/DDL/file/program statements blocked in the server's read-only session and, by privileges, even in a forced read-write transaction;
  - container: read-only rootfs, uid 10002, no capabilities, no-new-privileges, seccomp, 256 MB / 0.5 CPU / 64 pids, no mounts, only the project network, metadata service unreachable, listens on 127.0.0.1 only, not reachable on other host addresses;
  - logs contain no token, digest, password or header names, including when secrets are put in the query string; error responses never include exception text;
  - every response, including errors and `/healthz`, is `Cache-Control: no-store`.
- Findings fixed during validation: more than 20 query parameters returned 500 (now 400); parse-level errors (unknown verbs, bad versions) were uncached-unsafe HTML (now JSON `no-store`); unreadable requests crashed the access log; stalled clients printed tracebacks (now type only).

## Known limits
- Any PostgreSQL role can change its own password, and `default_transaction_read_only` can be overridden by the session. A caller who could run arbitrary SQL as `plugins_api` could therefore lock the API out (not read more, not write). The service has no path to arbitrary SQL (parameterised queries only); recovery is `ALTER ROLE ... PASSWORD` by the admin. Temporary tables are also possible in such a session.
- The API's environment (password, token digest) is visible to anyone who can run `docker inspect`; `docker compose config` prints it too. Both are root-only on this host.

- Production run (2026-12-11), 116 checks with the real `plugins_api` login and the pinned image: all pass (`verify_local.py` with `TOKEN_FILE`, `ENV_FILE`, `DB_ROLE`, `CONN_LIMIT`).

## Deployment state
Done: credentials and container on the host (steps 1-2), and the edge (steps 3-5, 2026-12-11).
1. `plugins_api` password and connection limit 8, set from stdin; a separate origin bearer whose digest is in a root-only env file (`API_TOKEN_SHA256`); the plaintext bearer is kept in the password manager.
2. `API_ENV_FILE` in the project `.env`; `docker compose -f compose.yaml -f compose.api.yaml --profile api up -d --build api`.
3. **No public origin hostname.** A Workers VPC service points at `127.0.0.1:8787` through the host's existing tunnel; the Worker reaches the API only through that binding.
4. **Worker** (separate repo, `obsidian-plugins/`): REST proxy `GET /obsidian-plugins/v1/<route>` and an MCP adapter `POST /obsidian-plugins/mcp` (stateless Streamable HTTP, one read-only tool per endpoint, strict argument schemas). Both check the caller bearer first, add the origin bearer, never cache. A path-scoped Access app (service-token policy) covers the route.
5. Verified from outside: no Access token → 403; Access token without bearer → 401; wrong bearer → 401; `POST` on REST → 405; unknown route → 404; correct → 200; and a real MCP SDK client (initialize, tools/list, all seven tools, rejected arguments, unknown plugin) all pass.

Remaining:
- Monitoring for `status.ingest.age_hours`.
- Dense discovery needs gateway `/embed/v1` and `/rerank/v1`.
- No automatic image updates for this compose project.
