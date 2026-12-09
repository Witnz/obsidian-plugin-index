"""Guards that keep a CI run diff-only: validate_repos --ci, profile.py bulk guard, refresh.py state checks, incremental hygiene."""
import json, os, subprocess, sys, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
CI = os.path.abspath(os.path.join(HERE, ".."))
TOOLS = os.path.abspath(os.path.join(CI, ".."))
sys.path.insert(0, TOOLS)


def dump(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f)


def run(script, *args, data=None, vault=None):
    env = {**os.environ}
    if data:
        env["PLUGINS_DATA"] = data
    if vault:
        env["PLUGINS_VAULT"] = vault
    return subprocess.run([sys.executable, script, *args], env=env, capture_output=True, text=True)


class ValidateCi(unittest.TestCase):
    def test_ci_requires_ids(self):
        with tempfile.TemporaryDirectory() as d:
            r = run(os.path.join(TOOLS, "validate_repos.py"), "--ci", data=d)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("--ci requires --ids", r.stderr)
            r = run(os.path.join(TOOLS, "validate_repos.py"), "--ci", "--full", "--ids", "a", data=d)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("--ci requires --ids", r.stderr)


class ProfileBulkGuard(unittest.TestCase):
    def test_refuses_whole_catalog_when_vault_is_empty(self):
        with tempfile.TemporaryDirectory() as d:
            repos = [{"id": f"p{i}", "name": f"P{i}", "description": "d", "exists": True, "readmeName": "README.md"} for i in range(20)]
            dump(os.path.join(d, "data", "repos.json"), repos)
            r = run(os.path.join(TOOLS, "profile.py"), data=os.path.join(d, "data"), vault=os.path.join(d, "empty-vault"))
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("refusing to profile the whole catalog", r.stderr)
            self.assertFalse(os.path.exists(os.path.join(d, "data", "profiles")))        # nothing written, no model called


class VerifyScope(unittest.TestCase):
    def test_prune_with_ids_leaves_other_cards_alone(self):
        setup = r"""
import json, os, sys
sys.path.insert(0, %r)
from common import *
import profile as P
repos = [{"id": i, "name": i.upper(), "description": "d", "exists": True, "readmeName": "README.md"} for i in ("a", "b", "c")]
save_json(jpath("repos.json"), repos)
for i in ("a", "b"):                                   # c has NO README on disk (like any non-batch plugin on a runner)
    write_text(os.path.join(plugin_dir(i), f"{i} - README.md"), "Does something useful with notes and tags. " * 5)
good = lambda i, c: {"id": i, "summary": "s", "problem": "p", "features": ["notes tags"], "use_cases": ["u"],
                     "requirements": {"desktop_only": None, "needs_api_key": False, "external_service": None, "needs_other_plugins": []},
                     "readme_quality": "good", "sourceHash": P.source_hash(c)}
rows = [good("a", P.card_input(repos[0])), {**good("b", P.card_input(repos[1])), "needs_api_key_typo": 1, "features": "not a list"},
        good("c", {"stale": "elsewhere"})]
os.makedirs(os.path.join(DATA, "profiles"), exist_ok=True)
write_text(os.path.join(DATA, "profiles", "gw.jsonl"), "".join(json.dumps(r) + "\n" for r in rows))
""" % TOOLS
        with tempfile.TemporaryDirectory() as d:
            env = {**os.environ, "PLUGINS_DATA": os.path.join(d, "data"), "PLUGINS_VAULT": os.path.join(d, "vault")}
            subprocess.run([sys.executable, "-c", setup], env=env, check=True)
            r = subprocess.run([sys.executable, os.path.join(TOOLS, "verify_profiles.py"), "gw", "--prune", "--ids", "a,b"],
                               env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            ids = [json.loads(l)["id"] for l in open(os.path.join(d, "data", "profiles", "gw.jsonl"), encoding="utf-8")]
            self.assertEqual(sorted(ids), ["a", "c"])          # b pruned (schema), c untouched although its README is absent
            r = subprocess.run([sys.executable, os.path.join(TOOLS, "verify_profiles.py"), "gw", "--prune"],
                               env=env, capture_output=True, text=True)
            ids = [json.loads(l)["id"] for l in open(os.path.join(d, "data", "profiles", "gw.jsonl"), encoding="utf-8")]
            self.assertEqual(ids, ["a"])                       # without --ids the same file loses c: the hazard the flag avoids


class SymlinkSafety(unittest.TestCase):
    """docs/wiki come from third-party clones. A symlink such as docs/x.md -> /proc/self/environ must never be copied."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.d = os.path.realpath(self.tmp.name)
        self.clone, self.out = os.path.join(d, "clone"), os.path.join(d, "out")
        os.makedirs(os.path.join(self.clone, "docs", "sub"))
        os.makedirs(os.path.join(d, "outside"))
        for p, t in ((os.path.join(self.clone, "docs", "real.md"), "real doc"),
                     (os.path.join(self.clone, "docs", "sub", "deep.md"), "deep doc"),
                     (os.path.join(self.clone, "config.md"), "inside the clone but outside docs"),
                     (os.path.join(d, "outside", "secret.md"), "TOP SECRET")):
            with open(p, "w") as f:
                f.write(t)
        try:
            os.symlink(os.path.join(d, "outside", "secret.md"), os.path.join(self.clone, "docs", "abs.md"))
            os.symlink(os.path.join("..", "..", "outside", "secret.md"), os.path.join(self.clone, "docs", "rel.md"))
            os.symlink(os.path.join("..", "config.md"), os.path.join(self.clone, "docs", "up.md"))
            os.symlink(os.path.join(d, "outside"), os.path.join(self.clone, "docs", "linkdir"), target_is_directory=True)
            os.symlink(os.path.join(d, "outside"), os.path.join(self.clone, "docs-link"), target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("this machine cannot create symlinks (runs on the Linux CI runner)")

    def tearDown(self):
        self.tmp.cleanup()

    def copied(self):
        return sorted(os.path.relpath(os.path.join(dp, f), self.out).replace(os.sep, "/")
                      for dp, _, fs in os.walk(self.out) for f in fs)

    def test_links_are_never_followed_or_copied(self):
        import download_docs as DD
        n = DD.copy_text_tree(os.path.join(self.clone, "docs"), self.out, root=self.clone)
        self.assertEqual(self.copied(), ["real.md", "sub/deep.md"])
        self.assertEqual(n, 2)
        self.assertNotIn("TOP SECRET", "".join(open(os.path.join(self.out, p)).read() for p in self.copied()))

    def test_docs_dir_that_is_itself_a_link_yields_nothing(self):
        import download_docs as DD
        self.assertEqual(DD.copy_text_tree(os.path.join(self.clone, "docs-link"), self.out, root=self.clone), 0)
        self.assertEqual(self.copied(), [])


class DocsForce(unittest.TestCase):
    """A restored state.json says docs/wiki are current although this machine's disk has none: --force must refetch,
    and a failed fetch must clear the marker so refresh.incomplete() re-queues the plugin."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.d = self.tmp.name
        repo = {"id": "p", "url": "file:///nonexistent/p", "docsDir": "docs", "hasWiki": False, "pushedAt": "T1", "exists": True}
        dump(os.path.join(d, "repos.json"), [repo])
        dump(os.path.join(d, "repo-fetch-list.json"), [])
        dump(os.path.join(d, "repo-plus-fetch-list.json"), [{"id": "p", "docsDir": "docs", "hasWiki": False, "url": repo["url"]}])
        dump(os.path.join(d, "state.json"), {"fetched": {"p": {"docs": "T1"}}})

    def tearDown(self):
        self.tmp.cleanup()

    def marker(self):
        return json.load(open(os.path.join(self.d, "state.json")))["fetched"]["p"].get("docs")

    def test_current_marker_skips_without_force(self):
        r = run(os.path.join(TOOLS, "download_docs.py"), "--ids", "p", data=self.d, vault=os.path.join(self.d, "v"))
        self.assertIn("docs/wiki jobs: 0", r.stdout, r.stderr)
        self.assertEqual(self.marker(), "T1")

    def test_force_refetches_and_failure_clears_marker(self):
        r = run(os.path.join(TOOLS, "download_docs.py"), "--ids", "p", "--force", data=self.d, vault=os.path.join(self.d, "v"))
        self.assertIn("docs/wiki jobs: 1", r.stdout, r.stderr)
        self.assertIn("FAIL p docs", r.stdout)
        self.assertIsNone(self.marker())


class QueueState(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, CI)
        import refresh
        self.f = lambda ci, ids, bad, queued, **k: refresh.next_ci_state(ci, ids, bad, queued, "T", max_attempts=3, **k)

    def test_failures_requeue_then_park_after_max_attempts(self):
        ci = {}
        for run_no in (1, 2):
            ci = self.f(ci, ["a", "b"], ["a"], ["q"])
            self.assertEqual(ci["pending"], ["a", "q"])                      # b completed: out of the queue
            self.assertEqual(ci["attempts"], {"a": run_no})
        ci = self.f(ci, ["a", "b"], ["a"], ["q"])
        self.assertEqual(ci["parked"], ["a"])
        self.assertEqual(ci["pending"], ["q"])                               # parked: no longer retried every day
        self.assertEqual(ci["last_published_at"], "T")

    def test_gateway_outage_requeues_without_counting_or_parking(self):
        ci = {}
        for _ in range(10):                                                   # ten days of an exhausted quota
            ci = self.f(ci, ["a"], ["a"], ["q"], no_penalty={"a"})            # a: only its card is missing
        self.assertEqual((ci["attempts"], ci["parked"]), ({}, []))
        self.assertIn("a", ci["pending"])                                     # still queued, never parked
        ci = self.f({}, ["a"], ["a"], [], no_penalty=set())                   # same failure without an outage does count
        self.assertEqual(ci["attempts"], {"a": 1})

    def test_success_resets_the_counter(self):
        ci = self.f({"attempts": {"a": 2}}, ["a"], [], [])
        self.assertEqual(ci["attempts"], {})
        self.assertEqual(ci["pending"], [])

    def test_new_upstream_change_or_dispatch_reopens_a_parked_plugin(self):
        parked = {"parked": ["a"], "attempts": {"a": 3}}
        ci = self.f(parked, ["x"], [], ["a"])                                # a is queued again by a new release
        self.assertEqual((ci["parked"], ci["pending"], ci["attempts"]), ([], ["a"], {}))
        ci = self.f(parked, ["a"], ["a"], [])                                # dispatched by hand, fails again: counts from 1
        self.assertEqual((ci["parked"], ci["pending"], ci["attempts"]), ([], ["a"], {"a": 1}))

    def test_stages_only_see_the_secrets_they_need(self):
        import refresh
        env = {"GATEWAY_TOKEN": "g", "CF_ACCESS_CLIENT_ID": "i", "GH_TOKEN": "h", "PERSONAL_PATTERN": "p", "PATH_LIKE": "keep"}
        old = dict(os.environ)
        os.environ.update(env)
        try:
            self.assertNotIn("GATEWAY_TOKEN", refresh.stage_env(refresh.GITHUB_ENV))
            self.assertEqual(refresh.stage_env(refresh.GITHUB_ENV)["GH_TOKEN"], "h")
            self.assertNotIn("GH_TOKEN", refresh.stage_env(refresh.GATEWAY_ENV))
            self.assertEqual(refresh.stage_env(refresh.GATEWAY_ENV)["GATEWAY_TOKEN"], "g")
            bare = refresh.stage_env()
            self.assertEqual({k for k in refresh.SECRET_ENV if k in bare}, set())
            self.assertEqual(bare["PATH_LIKE"], "keep")
        finally:
            os.environ.clear()
            os.environ.update(old)

    def test_untouched_parked_plugins_stay_parked(self):
        ci = self.f({"parked": ["a"], "attempts": {"a": 3}}, ["x"], [], [])
        self.assertEqual(ci["parked"], ["a"])


class RefreshGuards(unittest.TestCase):
    def state(self, d, boiler=True, cards=True):
        for n, v in (("registry.json", []), ("stats.json", {}), ("repos.json", []), ("state.json", {"ci": {}})):
            dump(os.path.join(d, n), v)
        if boiler:
            dump(os.path.join(d, "boilerplate.json"), [])
        if cards:
            for n in ("large", "glm", "merged"):
                os.makedirs(os.path.join(d, "profiles"), exist_ok=True)
                open(os.path.join(d, "profiles", n + ".jsonl"), "w").close()

    def test_missing_state_exits_2_and_changes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            self.state(d, boiler=False)
            r = run(os.path.join(CI, "refresh.py"), "--dry-run", data=d)
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn("boilerplate.json", r.stderr)

    def test_missing_card_files_exit_2_unless_no_ai(self):
        with tempfile.TemporaryDirectory() as d:
            self.state(d, cards=False)
            dump(os.path.join(d, "plan.json"), {"go": True, "reason": "x", "ids": ["a"], "pending": []})
            r = run(os.path.join(CI, "refresh.py"), "--dry-run", "--plan", os.path.join(d, "plan.json"), data=d)
            self.assertEqual(r.returncode, 2)
            self.assertIn("profiles/large.jsonl", r.stderr)          # else merge would rewrite merged.jsonl from the batch alone
            r = run(os.path.join(CI, "refresh.py"), "--dry-run", "--no-ai", "--plan", os.path.join(d, "plan.json"), data=d)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertNotIn("profile.py", r.stdout)

    def test_no_go_plan_changes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            self.state(d)
            dump(os.path.join(d, "plan.json"), {"go": False, "reason": "below threshold", "ids": [], "pending": ["x"]})
            r = run(os.path.join(CI, "refresh.py"), "--plan", os.path.join(d, "plan.json"), data=d)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("snapshot not advanced", r.stdout)
            self.assertEqual(json.load(open(os.path.join(d, "state.json"))), {"ci": {}})

    def test_dry_run_prints_diff_only_stages(self):
        with tempfile.TemporaryDirectory() as d:
            self.state(d)
            dump(os.path.join(d, "plan.json"), {"go": True, "reason": "x", "ids": ["a", "b"], "pending": []})
            r = run(os.path.join(CI, "refresh.py"), "--dry-run", "--plan", os.path.join(d, "plan.json"), data=d)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("validate_repos.py --ci --ids a,b", r.stdout)
            self.assertIn("download_docs.py --ids a,b", r.stdout)
            self.assertIn("--emit-plugins", r.stdout)
            self.assertIn("profile.py --backend gateway --tag gw --ids a,b", r.stdout)
            self.assertIn("verify_profiles.py gw --prune --ids a,b", r.stdout)
            self.assertIn("resolve_api_key_mode.py --backend gateway --ids a,b", r.stdout)
            self.assertIn("merge_profiles.py large glm gw", r.stdout)
            self.assertNotIn("run_all", r.stdout)
            self.assertNotIn("build_notes", r.stdout)
            self.assertEqual(json.load(open(os.path.join(d, "state.json"))), {"ci": {}})    # dry run: untouched


class IncrementalHygiene(unittest.TestCase):
    def test_only_requested_plugins_and_boilerplate(self):
        import hygiene
        text = ("# Foo\n\nThis plugin keeps your notes tidy by rewriting messy headings every time you save a note.\n\n"
                "## Usage\n\nOpen the command palette and run the Foo command to tidy the active note straight away.\n")
        bodies = [c["body"] for c in hygiene.chunk_doc(text)]
        self.assertTrue(bodies)
        with tempfile.TemporaryDirectory() as d:
            root, out = os.path.join(d, "plugins"), os.path.join(d, "out")
            for pid in ("foo", "bar", "baz"):
                p = os.path.join(root, pid[0], pid)
                os.makedirs(p)
                open(os.path.join(p, f"{pid} - README.md"), "w", encoding="utf-8").write(text)
            hygiene.emit_plugins(root, out, ["foo", "missing-plugin"], set())
            self.assertEqual(sorted(os.listdir(out)), ["foo.chunks.jsonl", "foo.pages.jsonl",
                                                       "missing-plugin.chunks.jsonl", "missing-plugin.pages.jsonl"])
            foo = [json.loads(l) for l in open(os.path.join(out, "foo.chunks.jsonl"), encoding="utf-8")]
            self.assertTrue(any(c["keep"] for c in foo))
            self.assertTrue(all(c["plugin"] == "foo" for c in foo))
            self.assertEqual(os.path.getsize(os.path.join(out, "missing-plugin.chunks.jsonl")), 0)   # explicit "no text now"
            boiler = {hygiene.norm_hash(b) for b in bodies}
            hygiene.emit_plugins(root, out, ["foo"], boiler)
            foo = [json.loads(l) for l in open(os.path.join(out, "foo.chunks.jsonl"), encoding="utf-8")]
            self.assertFalse(any(c["keep"] for c in foo))
            self.assertTrue(all(c["drop"] == "boilerplate" for c in foo))


if __name__ == "__main__":
    unittest.main()
