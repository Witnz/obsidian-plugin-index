import json, os, subprocess, sys, tempfile, threading, unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, TOOLS)
import gateway_client as G


class Handler(BaseHTTPRequestHandler):
    script = []          # list of (status, body dict, extra headers) consumed one per request
    seen = []

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        Handler.seen.append({"headers": dict(self.headers), "body": json.loads(self.rfile.read(n))})
        status, body, hdr = Handler.script.pop(0) if Handler.script else (200, {"result": "ok", "id": "x/y"}, {})
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        for k, v in hdr.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *a):
        pass


class GatewayClient(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        G.URL = f"http://127.0.0.1:{cls.srv.server_port}/summarize/v1"
        cls.sleep, G.time.sleep = G.time.sleep, lambda s: None
        os.environ.update(CF_ACCESS_CLIENT_ID="test-id", CF_ACCESS_CLIENT_SECRET="test-secret", GATEWAY_TOKEN="test-token")

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        G.time.sleep = cls.sleep

    def setUp(self):
        Handler.script, Handler.seen = [], []

    MSG = [{"role": "user", "content": "hi"}]

    def test_success_sends_credentials_and_caps_tokens(self):
        Handler.script = [(200, {"result": "answer", "provider": "p", "model": "m", "id": "p/m", "fallback_used": False}, {})]
        r = G.complete(self.MSG, max_tokens=99999)
        self.assertEqual((r["result"], r["id"]), ("answer", "p/m"))
        h = {k.lower(): v for k, v in Handler.seen[0]["headers"].items()}
        self.assertEqual(h["cf-access-client-id"], "test-id")
        self.assertEqual(h["cf-access-client-secret"], "test-secret")
        self.assertEqual(h["authorization"], "Bearer test-token")
        self.assertEqual(Handler.seen[0]["body"]["max_tokens"], 4000)

    def test_degraded_is_an_error_not_a_result(self):
        Handler.script = [(200, {"result": "extractive text", "degraded": True, "attempts": []}, {})]
        with self.assertRaises(G.Degraded):
            G.complete(self.MSG)

    def test_auth_failure_is_not_retried(self):
        Handler.script = [(403, {"error": "forbidden"}, {})] * 3
        with self.assertRaises(G.AuthError):
            G.complete(self.MSG)
        self.assertEqual(len(Handler.seen), 1)

    def test_rate_limit_then_success(self):
        Handler.script = [(429, {"error": "slow"}, {"Retry-After": "1"}), (200, {"result": "late", "id": "a/b"}, {})]
        self.assertEqual(G.complete(self.MSG)["result"], "late")
        self.assertEqual(len(Handler.seen), 2)

    def test_server_errors_give_up_after_attempts(self):
        Handler.script = [(502, {"error": "bad"}, {})] * 5
        with self.assertRaises(G.GatewayError):
            G.complete(self.MSG, attempts=3)
        self.assertEqual(len(Handler.seen), 3)

    def test_other_4xx_not_retried(self):
        Handler.script = [(400, {"error": "text or messages required"}, {})] * 3
        with self.assertRaises(G.GatewayError):
            G.complete(self.MSG)
        self.assertEqual(len(Handler.seen), 1)

    def test_missing_credentials(self):
        saved = os.environ.pop("GATEWAY_TOKEN")
        try:
            with self.assertRaises(G.AuthError):
                G.complete(self.MSG)
            self.assertEqual(Handler.seen, [])
        finally:
            os.environ["GATEWAY_TOKEN"] = saved

    def test_endpoint_is_never_hard_coded(self):
        url, saved = G.URL, os.environ.pop("GATEWAY_URL", None)
        G.URL = ""
        try:
            self.assertEqual(G.configured(), ["GATEWAY_URL"])
            with self.assertRaises(G.AuthError):
                G.complete(self.MSG)
            self.assertEqual(Handler.seen, [])
            os.environ["GATEWAY_URL"] = url
            self.assertEqual(G.configured(), [])
        finally:
            G.URL = url
            os.environ.pop("GATEWAY_URL", None)
            if saved is not None:
                os.environ["GATEWAY_URL"] = saved

    def test_no_secret_in_exception_text(self):
        Handler.script = [(403, {"error": "x"}, {})]
        try:
            G.complete(self.MSG)
        except G.AuthError as e:
            for s in ("test-secret", "test-token", "test-id"):
                self.assertNotIn(s, str(e))


class RunGateway(unittest.TestCase):
    def setUp(self):
        import profile as P
        self.P = P
        P.GATEWAY_FATAL.clear()
        self.orig = G.complete

    def tearDown(self):
        G.complete = self.orig
        self.P.GATEWAY_FATAL.clear()

    def batch(self, n):
        return [{"id": f"p{i}", "name": f"P{i}", "description": "d", "readme_excerpt": ""} for i in range(n)]

    def test_parses_array_and_records_model(self):
        cards = [{"id": "p0", "summary": "s"}, {"id": "p1", "summary": "t"}]
        G.complete = lambda *a, **k: {"result": "Here you go:\n" + json.dumps(cards) + "\nDone", "id": "cerebras/gpt-oss-120b", "provider": "cerebras"}
        out, usage, outcome, rc = self.P.run_gateway(self.batch(2), "ignored", "")
        self.assertEqual([c["id"] for c in out], ["p0", "p1"])
        self.assertEqual(usage["model_id"], "cerebras/gpt-oss-120b")
        self.assertEqual(rc, 0)

    def test_truncated_output_is_retried_as_halves(self):
        calls = []

        def fake(messages, **k):
            ids = [x["id"] for x in json.loads(messages[1]["content"].split("Plugins (JSON):\n")[1].split("\n\nReturn")[0])]
            calls.append(ids)
            if len(ids) > 2:
                return {"result": '[{"id": "p0", "summary": "cut off', "id": "m/1", "provider": "m"}
            return {"result": json.dumps([{"id": i, "summary": "s"} for i in ids]), "id": "m/1", "provider": "m"}
        G.complete = fake
        out, usage, outcome, rc = self.P.run_gateway(self.batch(4), "x", "")
        self.assertEqual(sorted(c["id"] for c in out), ["p0", "p1", "p2", "p3"])
        self.assertEqual(len(calls), 3)

    def test_degraded_returns_no_cards(self):
        def boom(*a, **k):
            raise G.Degraded("chain exhausted")
        G.complete = boom
        out, usage, outcome, rc = self.P.run_gateway(self.batch(3), "x", "")
        self.assertEqual((out, rc), ([], 1))

    def test_three_failed_calls_in_a_row_stop_further_gateway_calls(self):
        P = self.P
        P.GATEWAY_DOWN.clear(); P._down.update(fails=0, last="")
        n = []

        def exhausted(*a, **k):
            n.append(1)
            raise G.Degraded("model chain exhausted")
        G.complete = exhausted
        for _ in range(P.DOWN_AFTER):
            P.run_gateway(self.batch(2), "x", "")
        self.assertTrue(P.GATEWAY_DOWN.is_set())
        G.complete = lambda *a, **k: self.fail("must not call an exhausted gateway again")
        out, _, outcome, rc = P.run_gateway(self.batch(2), "x", "")
        self.assertEqual((out, rc, len(n)), ([], 1, P.DOWN_AFTER))
        self.assertIn("out of capacity", outcome)
        P.GATEWAY_DOWN.clear(); P._down.update(fails=0, last="")

    def test_a_success_resets_the_failure_count(self):
        P = self.P
        P.GATEWAY_DOWN.clear(); P._down.update(fails=0, last="")
        for ok in (False, False, True, False, False):
            P._gateway_result(ok, "e")
        self.assertFalse(P.GATEWAY_DOWN.is_set())
        P._down.update(fails=0, last="")

    def test_auth_failure_aborts_the_run_and_stops_other_workers(self):
        def deny(*a, **k):
            raise G.AuthError("HTTP 403")
        G.complete = deny
        with self.assertRaises(SystemExit):
            self.P.run_gateway(self.batch(3), "x", "")
        G.complete = lambda *a, **k: self.fail("must not call the gateway after an auth failure")
        out, _, outcome, rc = self.P.run_gateway(self.batch(3), "x", "")
        self.assertEqual((out, rc), ([], 1))


class KnownHashes(unittest.TestCase):
    """The gateway must not be asked for a card that any model already produced for the exact same input."""

    def test_union_over_models_and_missing_files(self):
        import profile as P
        with tempfile.TemporaryDirectory() as d:
            def put(tag, rows):
                with open(os.path.join(d, f"{tag}.jsonl"), "w", encoding="utf-8") as f:
                    f.write("".join(json.dumps(r) + "\n" for r in rows) + "\n")
            put("large", [{"id": "a", "sourceHash": "h1"}, {"id": "b", "sourceHash": "h2"}])
            put("glm", [{"id": "a", "sourceHash": "h3"}, {"id": "c"}])          # a card without a hash proves nothing
            k = P.known_hashes(d, {"gw", "large", "glm"})                        # gw.jsonl does not exist
            self.assertEqual(k, {"a": {"h1", "h3"}, "b": {"h2"}})


class MergeTags(unittest.TestCase):
    def card(self, pid, h, ts, model, summary, uc=("sync notes to git",)):
        return {"id": pid, "summary": summary, "problem": "p", "features": ["f"], "use_cases": list(uc),
                "requirements": {"needs_api_key": False}, "readme_quality": "good", "sourceHash": h, "model": model, "generatedAt": ts}

    def test_priority_stale_and_three_tags(self):
        with tempfile.TemporaryDirectory() as d:
            prof = os.path.join(d, "profiles")
            os.makedirs(prof)

            def w(tag, rows):
                open(os.path.join(prof, f"{tag}.jsonl"), "w", encoding="utf-8").write("".join(json.dumps(r) + "\n" for r in rows))
            w("large", [self.card("same", "h1", "2026-12-01", "L", "large said"), self.card("upd", "old", "2026-12-01", "L", "stale large")])
            w("glm", [self.card("same", "h1", "2026-12-01", "G", "glm said", ("export pdf files",)), self.card("upd", "old", "2026-12-01", "G", "stale glm")])
            w("gw", [self.card("upd", "new", "2026-12-09", "gw/m", "fresh gateway"), self.card("fresh", "n1", "2026-12-09", "gw/m", "only gateway")])
            json.dump([], open(os.path.join(d, "repos.json"), "w"))
            r = subprocess.run([sys.executable, os.path.join(TOOLS, "merge_profiles.py"), "large", "glm", "gw"],
                               env={**os.environ, "PLUGINS_DATA": d}, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            out = {j["id"]: j for j in map(json.loads, open(os.path.join(prof, "merged.jsonl"), encoding="utf-8"))}
            self.assertEqual(out["same"]["summary"], "large said")                 # priority: large beats glm
            self.assertEqual(out["same"]["models"], ["large", "glm"])
            self.assertEqual(out["same"]["use_cases"], ["sync notes to git", "export pdf files"])
            self.assertEqual(out["upd"]["summary"], "fresh gateway")               # stale large/glm ignored
            self.assertEqual(out["upd"]["models"], ["gw"])
            self.assertEqual(out["upd"]["model"], "gw/m")                          # which model wrote the card is recorded
            self.assertEqual(out["fresh"]["models"], ["gw"])


if __name__ == "__main__":
    unittest.main()
