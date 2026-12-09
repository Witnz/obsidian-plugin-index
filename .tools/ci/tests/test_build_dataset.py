import gzip, json, os, subprocess, sys, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
CI = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, CI)
import dataset as D


def w(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def rec(pid, n, text, keep=True, src="readme", path=None):
    return {"id": f"{pid}/x#{n}", "plugin": pid, "source": src, "path": path or f"{pid} - README.md", "n": n, "heading": ["H"],
            "kind": "content", "code_only": False, "keep": keep, "drop": None if keep else "short", "text": text,
            "embed": text, "hash": f"h-{pid}-{n}-{len(text)}"}


def jl(rows):
    return "".join(json.dumps(r) + "\n" for r in rows)


class Build(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name
        self.src = os.path.join(self.d, "src")
        self.corpus, self.data = os.path.join(self.d, "corpus"), os.path.join(self.d, "data")
        w(os.path.join(self.src, "registry.json"), json.dumps([{"id": i} for i in ("alpha", "beta", "gamma")]))
        w(os.path.join(self.src, "repos.json"), json.dumps([
            {"id": "alpha", "canonical": "o/alpha", "license": "MIT", "exists": True},
            {"id": "beta", "canonical": "o/beta", "license": None, "exists": True},
            {"id": "gamma", "canonical": "o/gamma", "license": "MIT", "exists": True},
            {"id": "old", "canonical": "o/old", "license": "MIT", "exists": True}]))
        w(os.path.join(self.src, "profiles", "merged.jsonl"), jl([{"id": "alpha"}, {"id": "beta"}]))
        w(os.path.join(self.src, "state.json"), "{}")
        w(os.path.join(self.src, "junk.bak"), "do not publish")
        w(os.path.join(self.src, "cache", "readme", "x.md"), "do not publish")
        self.full = os.path.join(self.d, "chunks.jsonl")
        w(self.full, jl([rec("alpha", 0, "alpha text one"), rec("alpha", 1, "dropped", keep=False), rec("alpha", 2, "alpha text two"),
                         rec("beta", 0, "beta text"), rec("gamma", 0, "gamma only dropped", keep=False), rec("old", 0, "old plugin text")]))

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *extra, check=True):
        r = subprocess.run([sys.executable, os.path.join(CI, "build_dataset.py"), "--corpus-dir", self.corpus, "--data-dir", self.data,
                            "--data-src", self.src, "--exclude", os.path.join(self.d, "exclude.json"), *extra],
                           capture_output=True, text=True)
        if check:
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def snap(self):
        out = {}
        for root in (self.corpus, self.data):
            for dp, _, fs in os.walk(root):
                for f in fs:
                    p = os.path.join(dp, f)
                    out[os.path.relpath(p, self.d)] = open(p, "rb").read()
        return out

    def seed(self):
        return self.run_cli("--chunks", self.full, "--full")

    def test_seed_layout_and_verify(self):
        r = self.seed()
        self.assertIn("changed=true seq=1", r.stdout)
        idx = json.load(open(os.path.join(self.corpus, "index.json")))
        self.assertEqual(sorted(idx["plugins"]), ["alpha", "beta", "old"])                 # gamma has no kept chunk
        self.assertEqual(idx["plugins"]["alpha"]["n"], 2)
        meta, chunks = D.parse_plugin(D.read_plugin_bytes(os.path.join(self.corpus, "plugins", "a", "alpha.jsonl.gz")))
        self.assertEqual((meta["repo"], meta["license"], meta["url"]), ("o/alpha", "MIT", "https://github.com/o/alpha"))
        self.assertEqual([c["text"] for c in chunks], ["alpha text one", "alpha text two"])
        self.assertEqual(set(chunks[0]), set(D.CHUNK_KEYS))
        man = json.load(open(os.path.join(self.data, "manifest.json")))
        self.assertEqual(man["counts"], {"plugins": 3, "chunks": 4, "cards": 2, "delisted": 1})
        self.assertEqual(man["delisted"], ["old"])                                          # in repos.json, not in registry
        self.assertEqual(D.verify(self.corpus, self.data), [])

    def test_only_whitelisted_state_is_published(self):
        self.seed()
        published = {os.path.relpath(os.path.join(dp, f), self.data).replace(os.sep, "/") for dp, _, fs in os.walk(self.data) for f in fs}
        self.assertEqual(published, {"manifest.json", "registry.json", "repos.json", "state.json", "profiles/merged.jsonl"})

    def test_rerun_is_a_no_op(self):
        self.seed()
        before = self.snap()
        r = self.run_cli("--chunks", self.full, "--full")
        self.assertIn("changed=false", r.stdout)
        self.assertEqual(self.snap(), before)

    def test_deterministic_across_builds(self):
        self.seed()
        a = self.snap()
        self.corpus, self.data = os.path.join(self.d, "corpus2"), os.path.join(self.d, "data2")
        self.seed()
        b = {k.replace("corpus2", "corpus", 1): v for k, v in self.snap().items() if k.startswith("corpus2")}
        self.assertTrue(b)
        for k, v in b.items():
            if not k.endswith("index.json"):                                            # index carries nothing time-dependent either,
                self.assertEqual(a[k], v, k)                                            # but only plugin files matter for git blobs

    def test_update_touches_only_changed_plugins_and_bumps_seq(self):
        self.seed()
        before = self.snap()
        delta = os.path.join(self.d, "delta")
        w(os.path.join(delta, "alpha.chunks.jsonl"), jl([rec("alpha", 0, "alpha text one"), rec("alpha", 2, "alpha CHANGED")]))
        w(os.path.join(delta, "beta.chunks.jsonl"), jl([rec("beta", 0, "beta text")]))           # unchanged
        r = self.run_cli("--delta-dir", delta, "--ids", "alpha,beta")
        self.assertIn("seq=2", r.stdout)
        self.assertIn("plugins_rewritten=1", r.stdout)
        after = self.snap()
        changed = {k for k in after if before.get(k) != after[k]}
        self.assertIn(os.path.join("corpus", "plugins", "a", "alpha.jsonl.gz"), changed)
        self.assertNotIn(os.path.join("corpus", "plugins", "b", "beta.jsonl.gz"), changed)       # byte-identical: git uploads nothing
        self.assertNotIn(os.path.join("corpus", "plugins", "o", "old.jsonl.gz"), changed)         # not in --ids: untouched
        self.assertEqual(D.verify(self.corpus, self.data), [])

    def test_plugin_with_no_text_left_is_removed(self):
        self.seed()
        delta = os.path.join(self.d, "delta")
        w(os.path.join(delta, "beta.chunks.jsonl"), jl([rec("beta", 0, "tiny", keep=False)]))
        self.run_cli("--delta-dir", delta, "--ids", "beta")
        self.assertFalse(os.path.exists(os.path.join(self.corpus, "plugins", "b", "beta.jsonl.gz")))
        self.assertNotIn("beta", json.load(open(os.path.join(self.corpus, "index.json")))["plugins"])
        self.assertEqual(D.verify(self.corpus, self.data), [])

    def test_takedown_list_removes_and_keeps_removed(self):
        self.seed()
        w(os.path.join(self.d, "exclude.json"), json.dumps({"plugins": ["alpha"]}))
        r = self.run_cli("--chunks", self.full, "--full")                          # full run: alpha's text is in the source again
        self.assertIn("changed=true seq=2", r.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.corpus, "plugins", "a", "alpha.jsonl.gz")))
        self.assertEqual(sorted(json.load(open(os.path.join(self.corpus, "index.json")))["plugins"]), ["beta", "old"])
        self.assertEqual(json.load(open(os.path.join(self.data, "manifest.json")))["excluded"], ["alpha"])
        delta = os.path.join(self.d, "delta")                                       # an incremental run must not bring it back
        w(os.path.join(delta, "alpha.chunks.jsonl"), jl([rec("alpha", 0, "alpha text one")]))
        self.run_cli("--delta-dir", delta, "--ids", "alpha")
        self.assertFalse(os.path.exists(os.path.join(self.corpus, "plugins", "a", "alpha.jsonl.gz")))
        self.assertEqual(D.verify(self.corpus, self.data), [])

    def test_takedown_covers_plugins_the_run_did_not_touch(self):
        self.seed()
        w(os.path.join(self.d, "exclude.json"), json.dumps({"plugins": ["old"]}))
        delta = os.path.join(self.d, "delta")
        w(os.path.join(delta, "beta.chunks.jsonl"), jl([rec("beta", 0, "beta text")]))
        self.run_cli("--delta-dir", delta, "--ids", "beta")
        self.assertFalse(os.path.exists(os.path.join(self.corpus, "plugins", "o", "old.jsonl.gz")))

    def test_output_may_not_overlap_the_pipeline_data_folder(self):
        """update_data prunes every file it does not publish: pointed at the state folder it would delete the state."""
        before = sorted(os.listdir(self.src))
        for corpus, data in ((self.corpus, self.src), (self.corpus, os.path.join(self.src, "sub")), (self.src, self.data),
                             (self.corpus, self.corpus), (self.d, self.data)):
            r = subprocess.run([sys.executable, os.path.join(CI, "build_dataset.py"), "--corpus-dir", corpus, "--data-dir", data,
                                "--data-src", self.src, "--chunks", self.full, "--full"], capture_output=True, text=True)
            self.assertNotEqual(r.returncode, 0, (corpus, data))
        self.assertEqual(sorted(os.listdir(self.src)), before)                       # nothing was deleted

    def test_bad_takedown_file_is_rejected(self):
        w(os.path.join(self.d, "exclude.json"), json.dumps({"plugins": "alpha"}))
        self.assertNotEqual(self.run_cli("--chunks", self.full, "--full", check=False).returncode, 0)

    def test_missing_delta_file_and_bad_args(self):
        self.seed()
        self.assertNotEqual(self.run_cli("--delta-dir", os.path.join(self.d, "nope"), "--ids", "alpha", check=False).returncode, 0)
        self.assertNotEqual(self.run_cli("--delta-dir", self.d, check=False).returncode, 0)                    # no --ids
        self.assertNotEqual(self.run_cli("--delta-dir", self.d, "--ids", "a", "--full", check=False).returncode, 0)

    def test_verify_detects_corruption(self):
        self.seed()
        p = os.path.join(self.corpus, "plugins", "a", "alpha.jsonl.gz")
        open(p, "wb").write(gzip.compress(b'{"v":1,"id":"alpha"}\n{"n":0}\n'))
        self.assertTrue(any("alpha" in x for x in D.verify(self.corpus, self.data)))
        w(os.path.join(self.data, "repos.json"), "[]")
        self.assertTrue(any("repos.json" in x for x in D.verify(self.corpus, self.data)))

    def test_verify_detects_seq_mismatch(self):
        self.seed()
        idx = json.load(open(os.path.join(self.corpus, "index.json")))
        idx["seq"] += 5
        w(os.path.join(self.corpus, "index.json"), json.dumps(idx))
        self.assertTrue(any("seq mismatch" in x for x in D.verify(self.corpus, self.data, full=False)))

    def test_unsafe_ids_rejected(self):
        for bad in ("../x", "a/b", ""):
            with self.assertRaises(ValueError):
                D.plugin_path(bad)


if __name__ == "__main__":
    unittest.main()
