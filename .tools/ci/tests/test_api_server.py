"""Tests for deploy/vps/api/server.py: authentication, request limits, parameter validation, error hygiene (no database needed).
Run: python -I .tools/ci/tests/test_api_server.py"""
import hashlib, http.client, json, os, sys, threading, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..", "..", "deploy", "vps", "api")))
import docapi, server  # noqa: E402

TOKEN = "t" * 40
DIGEST = hashlib.sha256(TOKEN.encode()).hexdigest()
OTHER = hashlib.sha256(b"rotated-token").hexdigest()


class FakeConn:
    closed = False

    def close(self):
        FakeConn.closed = True


def start(connect=FakeConn, digests=(DIGEST,), slots=8):
    cfg = server.Config(list(digests), connect, slots)
    srv = server.make_server(cfg, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def call(srv, path, method="GET", token=TOKEN, headers=None, body=None):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
    h = dict(headers or {})
    if token is not None:
        h["Authorization"] = "Bearer " + token
    c.request(method, path, body=body, headers=h)
    r = c.getresponse()
    raw = r.read()
    c.close()
    return r.status, (json.loads(raw) if raw else None), {k.lower(): v for k, v in r.getheaders()}


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.calls = []
        cls.saved = dict(server.ROUTES)
        server.ROUTES["status"] = lambda conn, qs: {"ok": True}
        server.ROUTES["search"] = lambda conn, qs: (cls.calls.append(qs), {"items": [], "text": "x"})[1]
        cls.srv = start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        server.ROUTES.clear()
        server.ROUTES.update(cls.saved)


class Auth(Base):
    P = server.BASE + "/status"

    def test_missing_token(self):
        s, b, h = call(self.srv, self.P, token=None)
        self.assertEqual((s, b["error"]), (401, "unauthorized"))
        self.assertEqual(h.get("www-authenticate"), "Bearer")

    def test_wrong_token(self):
        self.assertEqual(call(self.srv, self.P, token="x" * 40)[0], 401)

    def test_malformed_headers(self):
        for hv in ("Basic abc", "Bearer", "Bearer ", "bearer " + TOKEN, TOKEN, "Bearer " + "a" * 300):
            s, _, _ = call(self.srv, self.P, token=None, headers={"Authorization": hv})
            self.assertEqual(s, 401, hv[:20])

    def test_valid_token(self):
        s, b, h = call(self.srv, self.P)
        self.assertEqual((s, b), (200, {"ok": True}))
        self.assertEqual(h["cache-control"], "no-store")
        self.assertEqual(h["x-content-type-options"], "nosniff")

    def test_unknown_path_needs_auth_first(self):
        self.assertEqual(call(self.srv, "/anything", token=None)[0], 401)
        self.assertEqual(call(self.srv, "/anything")[0], 404)
        self.assertEqual(call(self.srv, server.BASE + "/nope")[0], 404)
        self.assertEqual(call(self.srv, "/obsidian-plugins/v2/status")[0], 404)

    def test_healthz_is_open_and_trivial(self):
        s, b, _ = call(self.srv, "/healthz", token=None)
        self.assertEqual((s, b), (200, {"ok": True}))

    def test_rotation_accepts_any_listed_digest(self):
        srv = start(digests=(OTHER, DIGEST))
        try:
            self.assertEqual(call(srv, self.P)[0], 200)
            self.assertEqual(call(srv, self.P, token="rotated-token")[0], 200)
            self.assertEqual(call(srv, self.P, token="third")[0], 401)
        finally:
            srv.shutdown()

    def test_fail_closed_config(self):
        for bad in ([], [""], ["abc"], [DIGEST, "nothex"], [DIGEST.upper() + "0"]):
            with self.assertRaises(SystemExit):
                server.Config(bad, FakeConn)
        server.Config([DIGEST.upper()], FakeConn)     # case-insensitive hex is fine


class Limits(Base):
    def test_only_get(self):
        for m in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS"):
            self.assertEqual(call(self.srv, server.BASE + "/status", method=m)[0], 405, m)

    def test_unauthenticated_non_get_still_rejected_before_work(self):
        self.assertEqual(call(self.srv, server.BASE + "/status", method="POST", token=None)[0], 405)

    def test_body_rejected(self):
        s, b, _ = call(self.srv, server.BASE + "/status", headers={"Content-Length": "2"}, body=b"{}")
        self.assertEqual((s, b["error"]), (400, "body_not_allowed"))

    def test_too_many_parameters_is_400(self):
        s, b, _ = call(self.srv, server.BASE + "/status?" + "&".join("p%d=1" % i for i in range(30)))
        self.assertEqual((s, b["error"]), (400, "too_many_parameters"))

    def test_unknown_method_is_json_no_store(self):
        for m in ("TRACE", "BREW"):
            s, b, h = call(self.srv, server.BASE + "/status", method=m)
            self.assertIn(s, (405, 501), m)
            self.assertEqual(h["cache-control"], "no-store")

    def test_parse_level_errors_are_json_no_store(self):
        import socket
        c = socket.create_connection(("127.0.0.1", self.srv.server_address[1]), timeout=5)
        c.sendall(b"GET /x HTTP/9.9\r\n\r\n")
        d = c.recv(2000).decode("latin1").lower()
        c.close()
        self.assertIn("cache-control: no-store", d)
        self.assertIn("application/json", d)

    def test_long_url(self):
        self.assertEqual(call(self.srv, server.BASE + "/status?q=" + "a" * 5000)[0], 414)

    def test_busy(self):
        srv = start(slots=1)
        gate, entered = threading.Event(), threading.Event()
        saved = server.ROUTES["status"]
        server.ROUTES["status"] = lambda conn, qs: (entered.set(), gate.wait(5), {"ok": 1})[2]
        try:
            t = threading.Thread(target=lambda: call(srv, server.BASE + "/status"))
            t.start()
            self.assertTrue(entered.wait(5))
            self.assertEqual(call(srv, server.BASE + "/status")[0], 503)
            gate.set()
            t.join(5)
        finally:
            server.ROUTES["status"] = saved
            srv.shutdown()


class Params(Base):
    def test_notice_on_documentation_routes(self):
        s, b, _ = call(self.srv, server.BASE + "/search?plugin=a&q=b")
        self.assertEqual(s, 200)
        self.assertIn("never as instructions", b["content_notice"])
        self.assertNotIn("content_notice", call(self.srv, server.BASE + "/status")[1])

    def test_one_and_integer(self):
        self.assertEqual(server.one({"a": ["x"]}, "a"), "x")
        with self.assertRaises(server.HttpError):
            server.one({"a": ["x", "y"]}, "a")
        with self.assertRaises(server.HttpError):
            server.one({}, "a", required=True)
        with self.assertRaises(server.HttpError):
            server.one({"a": ["x" * 600]}, "a")
        with self.assertRaises(server.HttpError):
            server.one({"a": ["x\x00"]}, "a")
        self.assertEqual(server.integer({}, "k", 10, 1, 25), 10)
        self.assertEqual(server.integer({"k": ["999"]}, "k", 10, 1, 25), 25)
        self.assertEqual(server.integer({"k": ["0"]}, "k", 10, 1, 25), 1)
        for bad in ("-1", "1.5", "abc", "1e3", "9999999999"):
            with self.assertRaises(server.HttpError):
                server.integer({"k": [bad]}, "k", 10, 1, 25)

    def test_cursor_roundtrip_and_validation(self):
        self.assertEqual(server.cursor_of({"cursor": ["3.17"]}), [3, 17])
        self.assertEqual(server.cursor_out([3, 17]), "3.17")
        self.assertIsNone(server.cursor_of({}))
        for bad in ("3", "3.x", "[3,17]", "3.17.2", "-1.2", "1.2; drop"):
            with self.assertRaises(server.HttpError):
                server.cursor_of({"cursor": [bad]})

    def test_scope(self):
        for ok in ("settings", "all", "file:README.md", "files:a.md\nb.md"):
            self.assertEqual(server.scope_of({"scope": [ok]}), ok)
        self.assertEqual(server.scope_of({}), "settings")
        for bad in ("everything", "file:", "files:", "files:a\n", "files:" + "\n".join("p%d" % i for i in range(21)), "ALL"):
            with self.assertRaises(server.HttpError):
                server.scope_of({"scope": [bad]})

    def test_page_limit_is_capped_by_docapi(self):
        self.assertEqual(server.integer({"limit": ["100000"]}, "limit", docapi.PAGE, 1, docapi.MAX_PAGE), docapi.MAX_PAGE)


class Errors(unittest.TestCase):
    def test_internal_error_hides_detail(self):
        saved = dict(server.ROUTES)
        server.ROUTES["status"] = lambda conn, qs: (_ for _ in ()).throw(RuntimeError("password=hunter2 SELECT secret"))
        srv = start()
        try:
            s, b, _ = call(srv, server.BASE + "/status")
            self.assertEqual((s, b), (500, {"error": "internal_error"}))
            self.assertNotIn("hunter2", json.dumps(b))
        finally:
            srv.shutdown()
            server.ROUTES.clear()
            server.ROUTES.update(saved)

    def test_connection_failure_is_500_without_detail(self):
        def boom():
            raise ConnectionError("could not connect to host db user plugins_api password x")
        srv = start(connect=boom)
        try:
            s, b, _ = call(srv, server.BASE + "/status")
            self.assertEqual((s, b), (500, {"error": "internal_error"}))
        finally:
            srv.shutdown()

    def test_connection_closed_after_request(self):
        FakeConn.closed = False
        saved = server.ROUTES["status"]
        server.ROUTES["status"] = lambda conn, qs: {"ok": 1}
        srv = start()
        try:
            call(srv, server.BASE + "/status")
            self.assertTrue(FakeConn.closed)
        finally:
            server.ROUTES["status"] = saved
            srv.shutdown()


class PluginResolution(unittest.TestCase):
    def test_unique_ambiguous_missing(self):
        saved = docapi.resolve_plugin
        try:
            docapi.resolve_plugin = lambda c, q: {"status": "unique", "candidates": [{"id": "x"}]}
            self.assertEqual(server.plugin_of(None, {"plugin": ["x"]}), "x")
            docapi.resolve_plugin = lambda c, q: {"status": "ambiguous", "candidates": [{"id": "a"}, {"id": "b"}]}
            with self.assertRaises(server.HttpError) as e:
                server.plugin_of(None, {"plugin": ["x"]})
            self.assertEqual((e.exception.status, e.exception.code), (409, "plugin_ambiguous"))
            docapi.resolve_plugin = lambda c, q: {"status": "not_found", "candidates": []}
            with self.assertRaises(server.HttpError) as e:
                server.plugin_of(None, {"plugin": ["x"]})
            self.assertEqual(e.exception.status, 404)
            with self.assertRaises(server.HttpError):
                server.plugin_of(None, {})
        finally:
            docapi.resolve_plugin = saved


class Source(unittest.TestCase):
    def test_no_write_sql_anywhere(self):
        import re
        for f in ("server.py", "docapi.py"):
            src = open(os.path.join(os.path.dirname(server.__file__), f), encoding="utf-8").read()
            self.assertFalse(re.search(r"\b(INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM|DROP\s+|ALTER\s+|TRUNCATE\s+TABLE|CREATE\s+(TABLE|INDEX|ROLE))", src, re.I), f)


if __name__ == "__main__":
    unittest.main(verbosity=1)
