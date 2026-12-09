import json, os, subprocess, sys, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
CI = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, CI)
sys.path.insert(0, HERE)
import dataset as D
import publish_gate as G
from test_build_dataset import w, rec, jl

TOKEN = "tok_4f9a2c7e1b8d3a6f"
PATTERN = r"acme-internal|10\.20\.30\."


class Gate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.d = self.tmp.name
        src = os.path.join(d, "src")
        w(os.path.join(src, "registry.json"), json.dumps([{"id": "alpha"}]))
        w(os.path.join(src, "repos.json"), json.dumps([{"id": "alpha", "canonical": "o/alpha", "license": "MIT", "exists": True}]))
        w(os.path.join(src, "profiles", "merged.jsonl"), jl([{"id": "alpha", "summary": "does things"}]))
        w(os.path.join(src, "state.json"), "{}")
        self.chunks = os.path.join(d, "chunks.jsonl")
        w(self.chunks, jl([rec("alpha", 0, "alpha explains tags"), rec("alpha", 1, "see 10.20.30.4 for the example server")]))
        self.corpus, self.data = os.path.join(d, "corpus"), os.path.join(d, "data")
        subprocess.run([sys.executable, os.path.join(CI, "build_dataset.py"), "--corpus-dir", self.corpus, "--data-dir", self.data,
                        "--data-src", src, "--chunks", self.chunks, "--full"], check=True, capture_output=True)
        self.env = {"PERSONAL_PATTERN": PATTERN, "GATEWAY_TOKEN": TOKEN, "GATEWAY_URL": "https://gw.example.test/v1/summarize",
                    "CF_ACCESS_CLIENT_ID": "cfid_0123456789", "CF_ACCESS_CLIENT_SECRET": "cfsecret_0123456789"}

    def tearDown(self):
        self.tmp.cleanup()

    def check(self, **env):
        return G.check(self.corpus, self.data, {**self.env, **env})

    def test_clean_dataset_passes_and_third_party_text_is_not_pattern_checked(self):
        self.assertEqual(self.check(), [])                       # the corpus chunk mentions 10.20.30.4: legitimate third-party text

    def test_secret_value_in_data_file_is_caught_and_never_printed(self):
        w(os.path.join(self.data, "profiles", "merged.jsonl"), jl([{"id": "alpha", "summary": f"error: bad token {TOKEN}"}]))
        bad = self.check()
        self.assertTrue(any("GATEWAY_TOKEN" in b and "merged.jsonl" in b for b in bad), bad)
        self.assertFalse(any(TOKEN in b for b in bad))

    def test_secret_value_inside_a_gzipped_corpus_file_is_caught(self):
        p = os.path.join(self.corpus, "plugins", "a", "alpha.jsonl.gz")
        meta, chunks = D.parse_plugin(D.read_plugin_bytes(p))
        chunks[0]["text"] += f" token={TOKEN}"
        open(p, "wb").write(D.gz(D.pack(meta, chunks)))
        self.assertTrue(any("alpha.jsonl.gz" in b and "GATEWAY_TOKEN" in b for b in self.check()))

    def test_short_values_are_ignored(self):
        self.assertEqual(self.check(GH_TOKEN="abc"), [])         # a 3-char "secret" would match everything

    def test_pattern_is_required(self):
        self.assertTrue(any("PERSONAL_PATTERN" in b for b in G.check(self.corpus, self.data, {"GATEWAY_TOKEN": TOKEN})))

    def test_gate_without_the_gateway_secrets_fails_unless_the_run_never_used_them(self):
        """The publish job holds no gateway secrets: running the gate there would grep for nothing and pass."""
        env = {k: v for k, v in self.env.items() if k != "GATEWAY_TOKEN"}
        bad = G.check(self.corpus, self.data, env)
        self.assertTrue(any("GATEWAY_TOKEN is not set" in b for b in bad), bad)
        self.assertEqual(G.check(self.corpus, self.data, env, expect_gateway=False), [])

    def test_personal_string_in_data_tree_is_caught(self):
        w(os.path.join(self.data, "profiles", "merged.jsonl"), jl([{"id": "alpha", "summary": "hosted at Acme-Internal"}]))
        self.assertTrue(any("personal-string pattern" in b for b in self.check()))

    def test_tampered_dataset_fails_verification(self):
        open(os.path.join(self.corpus, "plugins", "a", "alpha.jsonl.gz"), "wb").write(b"not gzip")
        self.assertTrue(self.check())

    def test_cli_exit_codes(self):
        cmd = [sys.executable, os.path.join(CI, "publish_gate.py"), "--corpus-dir", self.corpus, "--data-dir", self.data]
        ok = subprocess.run(cmd, env={**os.environ, **self.env}, capture_output=True, text=True)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        no = subprocess.run(cmd, env={k: v for k, v in os.environ.items() if k != "PERSONAL_PATTERN"}, capture_output=True, text=True)
        self.assertEqual(no.returncode, 1)
        self.assertNotIn(TOKEN, no.stdout + no.stderr)
        bare = {k: v for k, v in os.environ.items() if k not in G.SECRET_ENV}
        noai = subprocess.run(cmd + ["--no-ai"], env={**bare, "PERSONAL_PATTERN": PATTERN}, capture_output=True, text=True)
        self.assertEqual(noai.returncode, 0, noai.stderr)


if __name__ == "__main__":
    unittest.main()
