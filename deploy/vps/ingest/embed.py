"""Embed the chunk hashes that have no vector yet. Insert-only, idempotent, resumable, capped.

    python -I /app/embed.py [run] [--dry-run] [--max-hashes N] [--max-tokens N] [--max-usd X] [--allow-large] [--drift-action warn|stop]
    python -I /app/embed.py calibrate [--refs 20] [--repeats 5] [--spacing-s 30] [--split-xmin N]      # calls Azure; needs approval
    python -I /app/embed.py activate-calibration ID                                    # database write only

Exit codes: 0 ok / 1 partial (some hashes still without a vector) / 3 another embed or ingest run holds the lock /
            4 refused before any call (pending set above the caps) / 5 cap reached mid-run / 6 failed (circuit breaker, auth) /
            7 hard stop (wrong dimensions, unexpected deployment or response model).
Secrets: AZ_URL / AZ_KEY and the database password come from the environment only and are never logged.
Vectors are only ever INSERTed (ON CONFLICT DO NOTHING). Orphan vectors are never read, changed or deleted.
"""
import argparse
import hashlib
import json
import math
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import embedlib as L

EXIT = {"ok": 0, "partial": 1, "locked": 3, "refused": 4, "capped": 5, "failed": 6, "hardstop": 7}


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def sha(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


class Job:
    def __init__(self, conn, client, cfg, sleep=time.sleep):
        self.conn, self.client, self.cfg, self.sleep = conn, client, cfg, sleep
        self.run_id = None
        self.tokens = self.requests = self.embedded = self.quarantined = 0
        self.warnings = []
        self.response_models = set()
        self.consecutive_failures = 0
        self.canary = (None, None, None)       # n, min cosine, threshold
        self.expected_models = cfg.expect_models   # replaced by the model pinned in the active calibration, if any
        self.cal = None
        self.cap_tokens, self.cap_usd = cfg.max_tokens, cfg.max_usd      # per-job budget (calibration sets its own)
        self.holds_ingest = False

    # ---- small helpers -------------------------------------------------------------------------------------------
    def q1(self, sql, params=None):
        return self.conn.execute(sql, params or ()).fetchone()

    def warn(self, msg):
        if msg not in self.warnings:
            self.warnings.append(msg)
        log("WARNING:", msg)

    def usd(self):
        return L.usd(self.tokens, self.cfg.price_per_m)

    def has_ledger(self):
        return self.q1("SELECT to_regclass('embedding_failures') IS NOT NULL AND to_regclass('embedding_runs') IS NOT NULL")[0]

    # ---- locks ---------------------------------------------------------------------------------------------------
    def acquire(self):
        """Take the embed lock, then the ingest lock, and KEEP both until release(): while an embed run measures and records
        coverage, no ingest can change the chunks or the sequence under it. (ingest takes its lock with a non-blocking try and
        exits with an error message when it is held, so a timer firing during a run fails visibly and runs again at its next tick.)"""
        if not self.q1("SELECT pg_try_advisory_lock(%s)", (self.cfg.lock_id,))[0]:
            log("another embed run holds the lock; exiting")
            return False
        waited = 0.0
        while True:                                # an ingest run in progress means chunks are half-loaded: wait for it
            if self.q1("SELECT pg_try_advisory_lock(%s)", (self.cfg.ingest_lock_id,))[0]:
                self.holds_ingest = True
                return True
            if waited >= self.cfg.ingest_wait_s:
                log("ingest is still running; exiting without work")
                self.conn.execute("SELECT pg_advisory_unlock(%s)", (self.cfg.lock_id,))
                return False
            self.sleep(5)
            waited += 5

    def release(self):
        if self.holds_ingest:
            self.conn.execute("SELECT pg_advisory_unlock(%s)", (self.cfg.ingest_lock_id,))
            self.holds_ingest = False
        self.conn.execute("SELECT pg_advisory_unlock(%s)", (self.cfg.lock_id,))

    # ---- selection -----------------------------------------------------------------------------------------------
    def has_docs(self):
        return self.q1("SELECT to_regclass('doc_files') IS NOT NULL AND to_regclass('chunk_source') IS NOT NULL")[0]

    def pending(self):
        """Distinct hashes with no vector for this model and not in quarantine: [(hash, chars, working_only)].
        Ordinary documentation and cards first, working notes last, each group ordered by hash. A hash counts as working
        only if every chunk row that uses it is working (doc_class = 'working' or a working directory anywhere in its path), so text shared with
        ordinary documentation is never deferred."""
        m = self.cfg.model_key
        quarantine = ("AND NOT EXISTS (SELECT 1 FROM embedding_failures f WHERE f.model_key = %(m)s AND f.hash = c.hash AND f.retry_after > now())"
                      if self.has_ledger() else "")
        dirs = ", ".join("'" + d + "'" for d in L.WORKING_DIRS)
        if self.has_docs():
            sql = f"""WITH m AS (SELECT c.plugin_id, c.ord, c.hash, least(length(c.text), {L.MAX_CHARS}) len FROM chunks c
                                 WHERE NOT EXISTS (SELECT 1 FROM embeddings e WHERE e.model = %(m)s AND e.hash = c.hash) {quarantine})
                      SELECT m.hash, max(m.len),
                             bool_and(f.file_id IS NOT NULL AND (f.doc_class = 'working'
                                      OR string_to_array(lower(CASE WHEN position('/' IN f.path) > 0 THEN regexp_replace(f.path, '/[^/]*$', '')
                                                                    ELSE '' END), '/') && ARRAY[{dirs}])) AS wk
                      FROM m LEFT JOIN chunk_source s ON s.plugin_id = m.plugin_id AND s.ord = m.ord
                             LEFT JOIN doc_files f ON f.file_id = s.file_id
                      GROUP BY m.hash ORDER BY wk, m.hash"""
        else:
            sql = f"""SELECT c.hash, max(least(length(c.text), {L.MAX_CHARS})), false AS wk FROM chunks c
                      WHERE NOT EXISTS (SELECT 1 FROM embeddings e WHERE e.model = %(m)s AND e.hash = c.hash) {quarantine}
                      GROUP BY c.hash ORDER BY c.hash"""
        return self.conn.execute(sql, {"m": m}).fetchall()

    def missing_total(self):
        return self.q1("""SELECT count(DISTINCT c.hash) FROM chunks c
                          WHERE NOT EXISTS (SELECT 1 FROM embeddings e WHERE e.model = %s AND e.hash = c.hash)""", (self.cfg.model_key,))[0]

    # ---- run bookkeeping -----------------------------------------------------------------------------------------
    def start_run(self):
        st = self.q1("SELECT seq FROM ingest_state WHERE id = 1")
        self.ingest_seq = st[0] if st else None
        c = self.cfg
        caps = {"max_hashes": c.max_hashes, "max_tokens": c.max_tokens, "max_usd": c.max_usd, "allow_large": c.allow_large}
        self.conn.execute("UPDATE embedding_runs SET status = 'aborted', finished_at = now() WHERE status = 'running'")   # killed runs
        self.run_id = self.q1("""INSERT INTO embedding_runs (ingest_seq, status, model_key, deployment, api_version, dimensions, caps)
                                 VALUES (%s, 'running', %s, %s, %s, %s, %s) RETURNING run_id""",
                              (self.ingest_seq, c.model_key, self.client.deployment, self.client.api_version, c.dims, json.dumps(caps)))[0]

    def finish_run(self, status, pending_n=None, pending_chars=None, error=None):
        self.conn.execute("""UPDATE embedding_runs SET status = %s, finished_at = now(), response_model = %s,
                             pending_hashes = coalesce(%s, pending_hashes), pending_chars = coalesce(%s, pending_chars),
                             embedded = %s, quarantined = %s, requests = %s, tokens = %s, usd_est = %s,
                             canary_n = %s, canary_min_cos = %s, canary_threshold = %s, warnings = %s, error = %s
                             WHERE run_id = %s""",
                          (status, ",".join(sorted(self.response_models)) or None, pending_n, pending_chars, self.embedded,
                           self.quarantined, self.requests, self.tokens, round(self.usd(), 4), *self.canary,
                           json.dumps(self.warnings), error, self.run_id))

    def record_coverage(self, missing_at_start):
        if self.ingest_seq is None:
            return None
        m = self.cfg.model_key
        rows, distinct = self.q1("SELECT count(*), count(DISTINCT hash) FROM chunks")
        missing = self.missing_total()
        orphans = self.q1("""SELECT count(*) FROM embeddings e WHERE e.model = %s
                             AND NOT EXISTS (SELECT 1 FROM chunks c WHERE c.hash = e.hash)""", (m,))[0]
        quarantined = self.q1("SELECT count(*) FROM embedding_failures WHERE model_key = %s AND retry_after > now()", (m,))[0]
        pct = 100.0 * (1 - missing / distinct) if distinct else 100.0
        ing = self.q1("SELECT ingested_at FROM ingest_state WHERE id = 1")[0]
        self.conn.execute("""INSERT INTO embedding_coverage (ingest_seq, ingested_at, model_key, chunk_rows, distinct_hashes, missing_at_start,
                                                             missing_after, quarantined, orphans, coverage_pct, run_id)
                             VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                             ON CONFLICT (ingest_seq, model_key) DO UPDATE SET chunk_rows = EXCLUDED.chunk_rows, distinct_hashes = EXCLUDED.distinct_hashes,
                               missing_after = EXCLUDED.missing_after, quarantined = EXCLUDED.quarantined, orphans = EXCLUDED.orphans,
                               coverage_pct = EXCLUDED.coverage_pct, run_id = EXCLUDED.run_id, updated_at = now()""",
                          (self.ingest_seq, ing, m, rows, distinct, missing_at_start, missing, quarantined, orphans, round(pct, 4), self.run_id))
        return missing

    # ---- API calls -----------------------------------------------------------------------------------------------
    def call(self, inputs):
        """One request with retries. Before EVERY attempt (retries included) the remaining budget is checked; every response that
        comes back is counted (tokens, request, model) before it is validated, so short, wrong-model and wrong-dimension replies
        are accounted too. Validation is the hard-stop check: model, count and dimensions."""
        c = self.cfg

        def once():
            self.budget_check(inputs)
            try:
                resp = self.client.embed(inputs, c.dims)       # the ONLY call to the Azure client in this program (tests enforce it)
            except L.WrongDimension as e:                  # billed, and never right on retry: charge it, then stop
                self.requests += 1
                self.tokens += e.usage or 0
                raise L.HardStop(f"wrong dimensions in the response (expected {c.dims})") from None
            except L.Transient as e:                   # a failed attempt may still have been billed: charge it before any retry
                if e.usage is not None:
                    self.requests += 1
                    self.tokens += e.usage
                raise
            self.requests += 1
            self.tokens += resp.tokens
            self.response_models.add(resp.model)
            if len(resp.vectors) != len(inputs):
                raise L.Transient("short response")
            if self.expected_models is not None and resp.model not in self.expected_models:
                src = f"pinned by calibration {self.cal[0]}" if self.cal and self.cal[3] else "default"
                raise L.HardStop(f"unexpected response model {resp.model!r} (expected one of {list(self.expected_models)}, {src})")
            for v in resp.vectors:
                if len(v) != c.dims:
                    raise L.HardStop(f"wrong dimensions {len(v)} (expected {c.dims})")
            return resp

        return L.retry_call(once, c.retry, self.sleep)

    def budget_check(self, inputs):
        """Refuse an attempt that would take the job over its token or spend cap (estimated from characters)."""
        est = L.estimate_tokens(sum(len(t) for t in inputs))
        if self.tokens + est > self.cap_tokens or L.usd(self.tokens + est, self.cfg.price_per_m) > self.cap_usd:
            raise L.CapReached(f"next request would exceed the cap (tokens {self.tokens}+{est}, max {self.cap_tokens}; "
                               f"${self.usd():.4f}, max ${self.cap_usd})")

    # ---- storing -------------------------------------------------------------------------------------------------
    def store(self, results, tokens_this_call):
        """Insert vectors (never update or delete one) and the run counters in one transaction."""
        if not results:
            return 0
        hashes = [h for h, _ in results]
        lits = [L.vec_literal(v) for _, v in results]
        with self.conn.transaction():
            cur = self.conn.execute("""INSERT INTO embeddings (model, hash, vec, run_id)
                                       SELECT %s, t.h, t.v::halfvec, %s FROM unnest(%s::text[], %s::text[]) AS t(h, v)
                                       ON CONFLICT (model, hash) DO NOTHING""", (self.cfg.model_key, self.run_id, hashes, lits))
            n = cur.rowcount
            self.conn.execute("DELETE FROM embedding_failures WHERE model_key = %s AND hash = ANY(%s)", (self.cfg.model_key, hashes))
            self.embedded += n
            self.conn.execute("UPDATE embedding_runs SET embedded = %s, tokens = %s, requests = %s, usd_est = %s WHERE run_id = %s",
                              (self.embedded, self.tokens, self.requests, round(self.usd(), 4), self.run_id))
        if n < len(results):
            self.warn(f"{len(results) - n} vector(s) already existed (inserted by someone else meanwhile); kept as they were")
        return n

    def quarantine(self, h, error_class, detail=""):
        hours = self.cfg.quarantine_hours
        self.conn.execute("""INSERT INTO embedding_failures (model_key, hash, error_class, retry_after, run_id, detail)
                             VALUES (%s, %s, %s, now() + make_interval(hours => %s), %s, %s)
                             ON CONFLICT (model_key, hash) DO UPDATE SET error_class = EXCLUDED.error_class,
                               attempts = embedding_failures.attempts + 1, last_try_at = now(), retry_after = EXCLUDED.retry_after,
                               run_id = EXCLUDED.run_id, detail = EXCLUDED.detail""",
                          (self.cfg.model_key, h, error_class, hours, self.run_id, detail[:200]))
        self.quarantined += 1
        log(f"quarantined {h[:12]} ({error_class}) for {hours} h")

    # ---- embedding with bisection --------------------------------------------------------------------------------
    def embed_items(self, items):
        """items: [(hash, text)]. Every successful response is stored immediately, so spent tokens are never lost."""
        inputs = [L.prepare_input(t) for _, t in items]
        before = self.tokens
        try:
            resp = self.call(inputs)
        except L.BadRequest as e:
            if len(items) > 1:                                  # find the offending chunk by halving
                mid = len(items) // 2
                self.embed_items(items[:mid])
                self.embed_items(items[mid:])
                return
            return self.single_rejected(items[0], str(e))
        good = []
        for (h, _), v in zip(items, resp.vectors):
            bad = L.valid_vector(v, self.cfg.dims, self.cfg.norm_lo, self.cfg.norm_hi)
            if bad:
                self.quarantine(h, "bad_vector_" + bad)
            else:
                good.append((h, v))
        self.store(good, self.tokens - before)
        self.check_caps()

    def single_rejected(self, item, detail):
        """One chunk is rejected: retry it cut to 8000, 4000, 2000 characters like seed_embed.py, else quarantine."""
        h, t = item
        for cut in (8000, 4000, 2000):
            try:
                inputs = [L.prepare_input(t)[:cut]]
                resp = self.call(inputs)
            except L.BadRequest:
                continue
            if L.valid_vector(resp.vectors[0], self.cfg.dims, self.cfg.norm_lo, self.cfg.norm_hi):
                continue
            self.store([(h, resp.vectors[0])], 0)
            self.warn(f"chunk {h[:12]} accepted only when cut to {cut} characters")
            self.check_caps()
            return
        self.quarantine(h, "bad_request", detail)

    def check_caps(self):
        c = self.cfg
        if self.tokens >= self.cap_tokens or self.usd() >= self.cap_usd:
            raise L.CapReached(f"cap reached (tokens {self.tokens}, ${self.usd():.4f})")

    # ---- drift check ---------------------------------------------------------------------------------------------
    def active_calibration(self):
        if not self.has_ledger() or not self.has_calibration():
            return None
        c = self.cfg
        return self.q1("""SELECT calib_id, threshold, reference, pinned_response_model FROM embedding_calibration
                          WHERE status = 'active' AND model_key = %s AND deployment = %s AND api_version = %s AND dimensions = %s""",
                       (c.model_key, self.client.deployment, self.client.api_version, c.dims))

    def has_calibration(self):
        return self.q1("SELECT to_regclass('embedding_calibration') IS NOT NULL")[0]

    def canary_refs(self, cal):
        """(hash, text) pairs: the calibration's fixed references when calibrated, else a deterministic sample of stored vectors."""
        if cal:
            return [(r["hash"], r["text"]) for r in cal[2]][: self.cfg.canary_n]
        rows = self.conn.execute("""SELECT e.hash, c.text FROM embeddings e
                                    JOIN LATERAL (SELECT min(text) AS text FROM chunks WHERE hash = e.hash) c ON true
                                    WHERE e.model = %s AND c.text IS NOT NULL AND length(c.text) BETWEEN 20 AND 20000
                                    ORDER BY e.hash LIMIT %s""", (self.cfg.model_key, self.cfg.canary_n)).fetchall()
        return rows[: self.cfg.canary_n]

    def drift_check(self):
        cal = self.cal
        refs = self.canary_refs(cal)
        threshold = cal[1] if cal else None
        if not refs:
            self.warn("drift check skipped: no reference chunks available")
            return
        inputs = [L.prepare_input(t) for _, t in refs]
        resp = self.call(inputs)                                  # HardStop here on wrong dimensions or model
        bad = sorted({L.valid_vector(v, self.cfg.dims, self.cfg.norm_lo, self.cfg.norm_hi) for v in resp.vectors} - {""})
        if bad:                                                   # fail closed: a canary that is not a proper vector is drift
            msg = f"drift check: invalid canary vector(s) ({', '.join(bad)})"
            if self.cfg.drift_action == "stop":
                raise L.HardStop(msg)
            self.warn(msg)
            return
        stored = dict(self.conn.execute("SELECT hash, vec::text FROM embeddings WHERE model = %s AND hash = ANY(%s)",
                                        (self.cfg.model_key, [h for h, _ in refs])).fetchall())
        cos = [L.cosine(v, L.parse_vec(stored[h])) for (h, _), v in zip(refs, resp.vectors) if h in stored]
        if not cos:
            self.warn("drift check skipped: reference vectors not found")
            return
        if not all(math.isfinite(x) for x in cos):                # never let min() or a comparison decide on a NaN
            msg = "drift check: non-finite canary similarity"
            if self.cfg.drift_action == "stop":
                raise L.HardStop(msg)
            self.warn(msg)
            return
        lo = min(cos)
        self.canary = (len(cos), float(lo), threshold)
        if threshold is None:
            self.warn(f"drift check UNCALIBRATED: min cosine {lo:.5f} over {len(cos)} chunks recorded, no threshold applied")
        elif lo < threshold:
            msg = f"drift check below threshold: min cosine {lo:.5f} < {threshold:.5f}"
            if self.cfg.drift_action == "stop":
                raise L.HardStop(msg)
            self.warn(msg)
        else:
            log(f"drift check ok: min cosine {lo:.5f} >= {threshold:.5f} over {len(cos)} chunks")

    # ---- main flow -----------------------------------------------------------------------------------------------
    def texts_for(self, hashes):
        return {h: (t, k) for h, t, k in self.conn.execute(
            "SELECT hash, min(text), min(kind) FROM chunks WHERE hash = ANY(%s) GROUP BY hash", (hashes,))}

    def run(self):
        c = self.cfg
        if c.dry_run:
            return self.dry_run()
        if not self.acquire():
            return EXIT["locked"]
        self.start_run()
        pending_n = pending_chars = None
        missing_start = 0
        try:
            missing_start = self.missing_total()               # first, so even a refused run records the true starting gap
            if self.client.deployment != c.expect_deployment:
                raise L.HardStop(f"unexpected deployment {self.client.deployment!r} (expected {c.expect_deployment!r})")
            self.cal = self.active_calibration()
            if self.cal and self.cal[3]:
                self.expected_models = (self.cal[3],)
            todo = self.pending()
            pending_n, pending_chars = len(todo), sum(t[1] for t in todo)
            est = L.estimate_tokens(pending_chars)
            log(f"{pending_n} distinct hashes to embed ({pending_chars} chars, about {est} tokens, ${L.usd(est, c.price_per_m):.4f}); "
                f"{missing_start} without a vector in total")
            if not c.allow_large and (pending_n > c.max_hashes or est > c.max_tokens or L.usd(est, c.price_per_m) > c.max_usd):
                msg = f"refused: pending set ({pending_n} hashes, about {est} tokens) is above the caps; rerun with --allow-large after review"
                log(msg)
                self.finish_run("refused", pending_n, pending_chars, msg)
                self.record_coverage(missing_start)
                return EXIT["refused"]
            if pending_n:
                self.drift_check()
                self.process([t[0] for t in todo[: c.max_hashes]])          # the hash cap holds even with --allow-large
                if pending_n > c.max_hashes:
                    raise L.CapReached(f"hash cap {c.max_hashes} reached; {pending_n - c.max_hashes} hashes still pending")
            missing = self.record_coverage(missing_start)
            status = "noop" if not pending_n else ("completed" if missing == 0 else "partial")
            self.finish_run(status, pending_n, pending_chars)
            log(f"{status}: embedded {self.embedded}, quarantined {self.quarantined}, requests {self.requests}, tokens {self.tokens}, ${self.usd():.4f}; "
                f"still without a vector: {missing}")
            return EXIT["ok"] if missing in (0, None) else EXIT["partial"]
        except L.CapReached as e:
            return self.abort("capped", e, pending_n, pending_chars, missing_start, EXIT["capped"])
        except L.HardStop as e:
            return self.abort("hardstop", e, pending_n, pending_chars, missing_start, EXIT["hardstop"])
        except (L.CircuitOpen, L.Fatal, L.RetriesExhausted) as e:
            return self.abort("failed", e, pending_n, pending_chars, missing_start, EXIT["failed"])
        except Exception as e:                                 # anything unforeseen: record it, release the locks, exit 6
            return self.abort("failed", f"{type(e).__name__}: {str(e)[:200]}", pending_n, pending_chars, missing_start, EXIT["failed"])
        finally:
            self.release()

    def abort(self, status, err, pending_n, pending_chars, missing_start, code):
        log(f"{status.upper()}: {err}")
        try:
            self.record_coverage(missing_start)
        except Exception as e:                                 # bookkeeping must not hide the original outcome
            log(f"coverage not recorded: {type(e).__name__}")
        try:
            self.finish_run(status, pending_n, pending_chars, str(err)[:500])
        except Exception as e:
            log(f"run row not finalised: {type(e).__name__}")
        return code

    def process(self, hashes):
        c = self.cfg
        for i in range(0, len(hashes), c.batch):
            part = hashes[i:i + c.batch]
            texts = self.texts_for(part)
            items = []
            for h in part:
                if h not in texts:
                    continue                                       # chunk vanished (plugin reloaded meanwhile)
                t, kind = texts[h]
                if sha(t) != h:
                    if kind == "chunk":
                        self.quarantine(h, "hash_mismatch")
                        continue
                    self.warn("card text hash differs from its stored hash (NUL removal); embedded as stored")
                items.append((h, t))
            if not items:
                continue
            try:
                self.embed_items(items)
                self.consecutive_failures = 0
            except L.RetriesExhausted as e:
                self.consecutive_failures += 1
                log(f"batch {i // c.batch + 1} failed after retries ({e}); {self.consecutive_failures} in a row")
                if self.consecutive_failures >= c.breaker:
                    raise L.CircuitOpen(f"{self.consecutive_failures} consecutive failed batches") from None
            log(f"{min(i + c.batch, len(hashes))}/{len(hashes)} embedded {self.embedded} tokens {self.tokens} ${self.usd():.4f}")

    def dry_run(self):
        c = self.cfg
        todo = self.pending()
        chars = sum(t[1] for t in todo)
        wk = [t for t in todo if t[2]]
        wk_chars = sum(t[1] for t in wk)
        est = L.estimate_tokens(chars)
        within = len(todo) <= c.max_hashes and est <= c.max_tokens and L.usd(est, c.price_per_m) <= c.max_usd
        print(json.dumps({"dry_run": True, "model_key": c.model_key, "pending_hashes": len(todo), "pending_chars": chars,
                          "est_tokens": est, "est_usd": round(L.usd(est, c.price_per_m), 4), "within_caps": within,
                          "batches": -(-len(todo) // c.batch),
                          "working_pending_hashes": len(wk), "working_pending_chars": wk_chars,
                          "working_est_usd": round(L.usd(L.estimate_tokens(wk_chars), c.price_per_m), 4)}))
        return EXIT["ok"]


# ---- calibration -------------------------------------------------------------------------------------------------
def calibrate(conn, client, cfg, refs=20, repeats=5, spacing_s=30.0, sleep=time.sleep, split_xmin=None,
              max_tokens=40_000, max_usd=0.01, max_chars=3000):
    """Embed the same reference chunks `repeats` times and report, separately:
      fresh_vs_stored   fresh embedding vs the stored vector of the same chunk (what the drift check compares; the proposed
                        threshold comes from all of it combined). With split_xmin the stored vectors are sampled in two cohorts,
                        `seed` (row xmin < split_xmin) and `backfill` (>=), `refs` chunks from each, and reported per cohort;
      fresh_vs_fresh    fresh embedding vs another fresh embedding of the same chunk (is the service deterministic?).
    Every distribution reports n, min, p1, p50, max (plus mean, stdev). Exactly one response model must be seen; it is recorded
    and pinned only when the calibration is activated. The estimated tokens (all repeats) must fit max_tokens and max_usd BEFORE
    the first call. Writes one 'proposed' row; activation is a separate step."""
    job = Job(conn, client, cfg, sleep)
    job.expected_models = None                    # record whatever the API reports; activation pins it
    job.cap_tokens, job.cap_usd = max_tokens, max_usd      # the calibration's own budget, checked before every attempt
    if not job.acquire():
        return EXIT["locked"]
    try:
        if client.deployment != cfg.expect_deployment:
            raise L.HardStop(f"unexpected deployment {client.deployment!r}")
        cohorts = ([("seed", "e.xmin::text::bigint < %s"), ("backfill", "e.xmin::text::bigint >= %s")] if split_xmin is not None
                   else [("all", "%s IS NOT NULL")])
        pick, groups = [], {}
        for name, cond in cohorts:
            cand = conn.execute(f"""SELECT e.hash, c.text, e.vec::text FROM embeddings e
                                   JOIN LATERAL (SELECT min(text) AS text FROM chunks WHERE hash = e.hash) c ON true
                                   WHERE e.model = %s AND c.text IS NOT NULL AND length(c.text) BETWEEN 20 AND %s AND {cond}
                                   ORDER BY e.hash LIMIT 600""",
                                (cfg.model_key, max_chars, split_xmin if split_xmin is not None else 1)).fetchall()
            if len(cand) < refs:
                log(f"not enough reference candidates in cohort {name}")
                return EXIT["failed"]
            cand.sort(key=lambda x: len(x[1]))
            chosen = [cand[int(i * (len(cand) - 1) / max(refs - 1, 1))] for i in range(refs)]      # evenly spread over text length
            groups[name] = list(range(len(pick), len(pick) + len(chosen)))
            pick.extend(chosen)
        inputs = [L.prepare_input(t) for _, t, _ in pick]
        est_tokens = sum(L.estimate_tokens(len(t)) for t in inputs) * repeats
        est_usd = L.usd(est_tokens, cfg.price_per_m)
        log(f"calibration plan: {len(pick)} references x {repeats} repeats, about {est_tokens} tokens, about ${est_usd:.5f} "
            f"(caps {max_tokens} tokens / ${max_usd})")
        if est_tokens > max_tokens or est_usd > max_usd:
            raise L.HardStop(f"estimated {est_tokens} tokens / ${est_usd:.5f} exceeds the calibration cap before any call")
        stored = [L.parse_vec(v) for _, _, v in pick]
        runs = []
        for r in range(repeats):
            if r:
                sleep(spacing_s)
            resp = job.call(inputs)
            bad = sorted({L.valid_vector(v, cfg.dims, cfg.norm_lo, cfg.norm_hi) for v in resp.vectors} - {""})
            if bad:                                  # a nan, inf, zero or off-norm vector would corrupt the threshold: no row is written
                raise L.HardStop(f"calibration response {r + 1} has invalid vector(s) ({', '.join(bad)}); nothing recorded")
            runs.append(resp.vectors)
            if r < repeats - 1:
                job.check_caps()                     # what the response reported is charged: over a cap, stop before waiting and calling again
        tokens = job.tokens                          # everything billed, including discarded short or retried responses
        if len(job.response_models) != 1:
            raise L.HardStop(f"calibration saw {len(job.response_models)} different response models: {sorted(job.response_models)}")
        model = next(iter(job.response_models))
        vs = {name: [L.cosine(runs[r][i], stored[i]) for r in range(repeats) for i in idx] for name, idx in groups.items()}
        every = [x for v in vs.values() for x in v]
        between = [L.cosine(runs[a][i], runs[b][i]) for a in range(repeats) for b in range(a + 1, repeats) for i in range(len(pick))]
        try:
            stats = L.calibration_stats(every)
        except ValueError as e:
            raise L.HardStop(f"{e}; nothing recorded") from None
        breach = None                                # the last (or only) response has no next request to trigger the pre-call check
        if job.tokens > job.cap_tokens or job.usd() > job.cap_usd:
            breach = {"tokens": job.tokens, "cap_tokens": job.cap_tokens, "usd": round(job.usd(), 5), "cap_usd": job.cap_usd}
        observed = {"fresh_vs_stored": {**L.dist_stats(every), "margin": stats["margin"], "threshold": stats["threshold"]},
                    "by_cohort": {name: L.dist_stats(v) for name, v in vs.items()},
                    "fresh_vs_fresh": L.dist_stats(between), "threshold_basis": "fresh_vs_stored (all cohorts combined)",
                    "split_xmin": split_xmin, "response_model": model, "tokens": tokens, "refs_per_cohort": refs, "repeats": repeats,
                    "dimensions": cfg.dims, "usd_est": round(L.usd(tokens, cfg.price_per_m), 5)}
        if breach:
            observed["stored_after_cap_breach"] = breach
        row = conn.execute("""INSERT INTO embedding_calibration (model_key, deployment, api_version, dimensions, response_model, repeats,
                                                                 reference, observed, threshold, status)
                              VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'proposed') RETURNING calib_id""",
                           (cfg.model_key, client.deployment, client.api_version, cfg.dims, model, repeats,
                            json.dumps([{"hash": h, "text": t} for h, t, _ in pick]), json.dumps(observed),
                            float(stats["threshold"]))).fetchone()

        def line(label, d):
            if not d["n"]:
                return f"  {label:<24} n 0"
            return f"  {label:<24} n {d['n']}, min {d['min']:.6f}, p1 {d['p1']:.6f}, p50 {d['p50']:.6f}, max {d['max']:.6f}"
        log(f"calibration {row[0]} proposed; deployment {client.deployment!r}, api-version {client.api_version!r}, "
            f"response model {model!r}, dimensions {cfg.dims}, tokens {tokens}, cost ${observed['usd_est']}")
        for name, d in observed["by_cohort"].items():
            log(line(f"fresh vs {name}", d))
        log(line("fresh vs stored (all)", observed["fresh_vs_stored"]) + f" -> threshold {stats['threshold']:.5f}")
        log(line("fresh vs fresh", observed["fresh_vs_fresh"]))
        if breach:
            log(f"WARNING: stored after a cap breach: the last response took the calibration to {breach['tokens']} tokens / ${breach['usd']} "
                f"(caps {breach['cap_tokens']} / ${breach['cap_usd']}). Activation needs: activate-calibration {row[0]} --confirm-breach")
            return EXIT["capped"]
        log(f"  activate (this also pins the response model) with: activate-calibration {row[0]}")
        return EXIT["ok"]
    except L.HardStop as e:
        log("HARDSTOP:", e)
        return EXIT["hardstop"]
    except L.CapReached as e:
        log("CAPPED:", e)
        return EXIT["capped"]
    except (L.RetriesExhausted, L.Fatal) as e:
        log("FAILED:", e)
        return EXIT["failed"]
    except Exception as e:
        log(f"FAILED: {type(e).__name__}: {str(e)[:200]}")
        return EXIT["failed"]
    finally:
        job.release()


def activate(conn, cfg, calib_id, confirm_breach=False):
    """Make a proposed calibration the active one and pin its response model as the expected value for the hard stop."""
    with conn.transaction():
        row = conn.execute("""SELECT model_key, deployment, api_version, dimensions, status, response_model, observed
                              FROM embedding_calibration WHERE calib_id = %s FOR UPDATE""", (calib_id,)).fetchone()
        if not row or row[4] == "retired":
            log("no such proposed or active calibration")
            return EXIT["failed"]
        breach = (row[6] or {}).get("stored_after_cap_breach")
        if breach:
            log(f"calibration {calib_id} was stored after a cap breach: {breach['tokens']} tokens / ${breach['usd']} against caps "
                f"{breach['cap_tokens']} / ${breach['cap_usd']}")
            if not confirm_breach:
                log(f"REFUSED: activate it only knowingly: activate-calibration {calib_id} --confirm-breach")
                return EXIT["refused"]
        if not row[5] or "," in row[5]:
            log(f"calibration {calib_id} has no single recorded response model ({row[5]!r}); not activated")
            return EXIT["failed"]
        conn.execute("""UPDATE embedding_calibration SET status = 'retired' WHERE status = 'active' AND model_key = %s AND deployment = %s
                        AND api_version = %s AND dimensions = %s AND calib_id <> %s""", (*row[:4], calib_id))
        conn.execute("""UPDATE embedding_calibration SET status = 'active', pinned_response_model = response_model,
                        activated_at = coalesce(activated_at, now()) WHERE calib_id = %s""", (calib_id,))
    log(f"calibration {calib_id} is active; response model {row[5]!r} is now the expected value for the hard stop")
    return EXIT["ok"]


# ---- CLI ---------------------------------------------------------------------------------------------------------
PRIVILEGE_SQL = """
WITH t AS (SELECT oid, relowner, relacl FROM pg_class WHERE oid = to_regclass('embeddings')),
mine AS (SELECT r.oid, r.rolsuper FROM pg_roles r WHERE pg_has_role(current_user, r.oid, 'MEMBER')),
acl AS (SELECT a.grantee, a.privilege_type, NULL::text AS col
          FROM t, aclexplode(coalesce(t.relacl, acldefault('r', t.relowner))) a
        UNION ALL
        SELECT a.grantee, a.privilege_type, att.attname
          FROM t JOIN pg_attribute att ON att.attrelid = t.oid AND att.attnum > 0 AND NOT att.attisdropped AND att.attacl IS NOT NULL,
               aclexplode(att.attacl) a)
SELECT (SELECT count(*) FROM t) > 0,
       coalesce((SELECT bool_or(rolsuper) FROM mine), false),
       coalesce((SELECT pg_has_role(current_user, relowner, 'MEMBER') FROM t), false),
       coalesce((SELECT array_agg(DISTINCT privilege_type || coalesce(' (' || col || ')', '')) FROM acl
                  WHERE (grantee = 0 OR grantee IN (SELECT oid FROM mine)) AND privilege_type NOT IN ('SELECT', 'INSERT')), ARRAY[]::text[])
"""
# Allow-list, not a list of bad privileges: for current_user and every role it is a member of (inherited or not, because SET ROLE
# works either way) plus PUBLIC, the table-level and column-level privileges on embeddings must be a subset of {SELECT, INSERT}.


def connect():
    """No default user: the job connects as the role it is given. Normally plugins_embed (migration 0004)."""
    user, password = os.environ.get("PGUSER"), os.environ.get("POSTGRES_PASSWORD")
    if not user:
        raise L.Refused("PGUSER must be set (the embed role, plugins_embed); there is no default database user")
    if not password:
        raise L.Refused("POSTGRES_PASSWORD must be set")
    import psycopg
    conn = psycopg.connect(host=os.environ.get("PGHOST", "db"), dbname=os.environ.get("PGDATABASE", "plugins"),
                           user=user, password=password, autocommit=True)
    try:
        row = conn.execute(PRIVILEGE_SQL).fetchone()
    except Exception as e:
        conn.close()
        raise L.Refused(f"cannot check the privileges of {user!r} on embeddings ({type(e).__name__})") from None
    found, superuser, owner, bad = row
    problems = ([] if found else ["table embeddings not found"]) + (["is or inherits a superuser"] if superuser else []) \
        + (["owns embeddings or is a member of its owner"] if owner else []) + ([f"holds {', '.join(bad)}"] if bad else [])
    if problems:
        conn.close()
        raise L.Refused(f"database role {user!r} is not insert-only on embeddings ({'; '.join(problems)}); only SELECT and INSERT may be "
                        "held, directly, through a role it is a member of, or through PUBLIC; connect as plugins_embed")
    return conn


COMMANDS = ["run", "calibrate", "activate-calibration"]
DRY_RUN_COMMANDS = ("run",)            # kept for readers; the truth is COMMAND_FLAGS (a test keeps the two equal)


NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
# name -> (kind, smallest allowed, largest allowed); every numeric flag and EMBED_* variable goes through parse_positive_finite
LIMITS = {"--max-hashes": ("int", 1, 10_000_000), "--max-tokens": ("int", 1, 10 ** 12), "--max-usd": ("float", 0, 10_000.0),
          "--split-xmin": ("int", 1, 2 ** 32), "--refs": ("int", 1, 600), "--repeats": ("int", 1, 100), "--spacing-s": ("float", None, 3600.0)}
VALUE_FLAGS = ("--max-hashes", "--max-tokens", "--max-usd", "--split-xmin", "--refs", "--repeats", "--spacing-s", "--drift-action")
BOOL_FLAGS = ("--dry-run", "--allow-large", "--confirm-breach")
# The one table of what each command accepts. Everything else is refused (exit 4) before any connection, so a flag added to the
# parser without a row here is refused for every command, and a command without a row accepts no flag at all.
COMMAND_FLAGS = {"run": {"--dry-run", "--max-hashes", "--max-tokens", "--max-usd", "--allow-large", "--drift-action"},
                 "calibrate": {"--split-xmin", "--refs", "--repeats", "--spacing-s"},
                 "activate-calibration": {"--confirm-breach"}}
TAKES_ARG = ("activate-calibration",)


def parse_positive_finite(text, name, kind="float", allow_zero=False, ceiling=None):
    """The one reader of numeric settings (CLI flags and EMBED_* variables): a finite number above zero (zero allowed only when
    allow_zero), at most `ceiling`. A count is plain ASCII digits. nan, inf, -inf, negatives, zero, "", junk, bool-like words and
    anything above the ceiling raise Refused naming the setting."""
    if not isinstance(text, str):
        raise L.Refused(f"{name} is not set to a number")
    if kind == "int":
        if not re.fullmatch(r"[0-9]{1,18}", text):
            raise L.Refused(f"{name} must be a whole number above zero (got {text[:30]!r})")
        v = int(text)
    else:
        try:
            if not text.isascii() or "_" in text:       # float() also reads other scripts' digits and 1_0
                raise ValueError
            v = float(text)
        except ValueError:
            raise L.Refused(f"{name} must be a finite number above zero (got {text[:30]!r})") from None
        if not math.isfinite(v):
            raise L.Refused(f"{name} must be a finite number above zero (got {text[:30]!r})")
    if v < 0 or (v == 0 and not allow_zero):
        raise L.Refused(f"{name} must be above zero (got {text[:30]!r})")
    if ceiling is not None and v > ceiling:
        raise L.Refused(f"{name} is above its ceiling {ceiling} (got {text[:30]!r})")
    return v


def setting(text, flag):
    kind, lo, hi = LIMITS[flag]
    return parse_positive_finite(text, flag, kind, allow_zero=lo is None, ceiling=hi)


def parse_names(text, name):
    items = text.split(",")
    if not all(NAME_RE.fullmatch(i) for i in items):
        raise L.Refused(f"{name} must be a comma-separated list of plain names (letters, digits, . _ -), none empty")
    return tuple(items)


def parse_calibration_id(text):
    """A positive whole number of at most nine ASCII digits, else None."""
    if text is None or not re.fullmatch(r"[0-9]{1,9}", text) or int(text) < 1:
        return None
    return int(text)


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise L.Refused(message)


def bind_values(argv):
    """`--max-usd -inf` -> `--max-usd=-inf`, so argparse cannot read a value as an option."""
    out, i = [], 0
    while i < len(argv):
        if argv[i] in VALUE_FLAGS and i + 1 < len(argv):
            out.append(argv[i] + "=" + argv[i + 1])
            i += 2
        else:
            out.append(argv[i])
            i += 1
    return out


def flags_given(argv):
    return [t.split("=", 1)[0] for t in argv if t.startswith("--")]


def check_command_flags(command, argv, arg):
    """None when the combination is allowed, else the reason. Pure: no connection, no environment."""
    allowed = COMMAND_FLAGS.get(command, set())
    for f in flags_given(argv):
        if f not in allowed:
            return f"{f} is not accepted by {command}" + (" (it would write)" if f == "--dry-run" else "")
    if arg is not None and command not in TAKES_ARG:
        return f"{command} takes no argument (got {arg[:30]!r})"
    return None


def build_parser():
    ap = Parser(allow_abbrev=False)
    ap.add_argument("command", nargs="?", default="run", choices=COMMANDS)
    ap.add_argument("arg", nargs="?")
    for f in BOOL_FLAGS:
        ap.add_argument(f, action="store_true")
    ap.add_argument("--split-xmin", default=None)
    ap.add_argument("--max-hashes", default=os.environ.get("EMBED_MAX_HASHES", "20000"))      # strings: validated below, exit 4 not argparse's 2
    ap.add_argument("--max-tokens", default=os.environ.get("EMBED_MAX_TOKENS", "5000000"))
    ap.add_argument("--max-usd", default=os.environ.get("EMBED_MAX_USD", "1.0"))
    ap.add_argument("--drift-action", default="warn")
    ap.add_argument("--refs", default="20")
    ap.add_argument("--repeats", default="5")
    ap.add_argument("--spacing-s", default="30")
    return ap


def main(argv=None):
    ap = build_parser()
    argv = bind_values(list(sys.argv[1:] if argv is None else argv))
    try:
        a = ap.parse_args(argv)
        why = check_command_flags(a.command, argv, a.arg)
        if why:
            raise L.Refused(why)
        if a.drift_action not in ("warn", "stop"):
            raise L.Refused(f"--drift-action must be warn or stop (got {a.drift_action[:30]!r})")
        for f in ("--max-hashes", "--max-tokens", "--max-usd"):                # the EMBED_MAX_* defaults are checked for every command
            attr = f[2:].replace("-", "_")
            setattr(a, attr, setting(getattr(a, attr), f))           # the environment defaults pass through the same reader
        if a.command == "calibrate":
            for f in ("--refs", "--repeats", "--spacing-s") + (("--split-xmin",) if a.split_xmin is not None else ()):
                attr = f[2:].replace("-", "_")
                setattr(a, attr, setting(getattr(a, attr), f))
        calib_id = None
        if a.command == "activate-calibration":
            calib_id = parse_calibration_id(a.arg)
            if calib_id is None:
                raise L.Refused(f"activate-calibration needs a calibration id: a positive whole number, for example `activate-calibration 3` (got {str(a.arg)[:30]!r})")
        cfg = L.Cfg(model_key=parse_names(os.environ.get("EMBED_MODEL_KEY", L.Cfg.model_key), "EMBED_MODEL_KEY")[0],
                    expect_deployment=parse_names(os.environ.get("EMBED_EXPECT_DEPLOYMENT", L.Cfg.expect_deployment), "EMBED_EXPECT_DEPLOYMENT")[0],
                    expect_models=parse_names(os.environ.get("EMBED_EXPECT_MODELS", "text-embedding-3-large"), "EMBED_EXPECT_MODELS"),
                    max_hashes=a.max_hashes if a.command == "run" else L.Cfg.max_hashes,
                    max_tokens=a.max_tokens if a.command == "run" else L.Cfg.max_tokens,
                    max_usd=a.max_usd if a.command == "run" else L.Cfg.max_usd,
                    allow_large=a.allow_large, dry_run=a.dry_run, drift_action=a.drift_action)
    except L.Refused as e:
        log("REFUSED:", e)
        return EXIT["refused"]
    client = None
    if a.command == "calibrate" or (a.command == "run" and not a.dry_run):      # the Azure settings are checked before any connection
        try:
            if not os.environ.get("AZ_URL") or not os.environ.get("AZ_KEY"):
                raise L.Refused("AZ_URL and AZ_KEY must be set (see embed.env.example)")
            client = L.AzureClient(os.environ["AZ_URL"], os.environ["AZ_KEY"])
        except L.Refused as e:
            log("REFUSED:", e)
            return EXIT["refused"]
    try:
        conn = connect()
    except L.Refused as e:
        log("REFUSED:", e)
        return EXIT["refused"]
    except Exception as e:                  # psycopg.Error: bad password, database down, network. Never print the server's text
        log(f"FAILED: cannot connect to the database ({type(e).__name__}); check PGHOST, PGUSER and POSTGRES_PASSWORD")
        return EXIT["failed"]
    if a.command == "activate-calibration":
        return activate(conn, cfg, calib_id, a.confirm_breach)
    if a.command == "calibrate":
        return calibrate(conn, client, cfg, a.refs, a.repeats, a.spacing_s, split_xmin=a.split_xmin)
    return Job(conn, client, cfg).run()


if __name__ == "__main__":
    sys.exit(main())
