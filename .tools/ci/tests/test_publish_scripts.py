"""scripts/ci-restore.sh and scripts/ci-publish.sh against a local bare repository standing in for GitHub."""
import base64, json, os, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
TOKEN = "ghs_FAKE0123456789abcdefTOKEN"


def find_bash():
    pf = os.environ.get("ProgramFiles")
    git_bash = os.path.join(pf, "Git", "bin", "bash.exe") if pf else None      # on Windows prefer Git Bash over WSL's bash.exe
    for c in (git_bash, shutil.which("bash")):
        if c and os.path.exists(c):
            return c
    return None


BASH = find_bash()


def git(*a, cwd=None, check=True):
    r = subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True)
    if check and r.returncode:
        raise AssertionError(f"git {a}: {r.stderr}")
    return r.stdout.strip()


def write(root, files):
    for rel, text in files.items():
        p = Path(root, *rel.split("/"))
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8", newline="\n")


@unittest.skipUnless(BASH and shutil.which("git"), "needs bash and git")
class Scripts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.t = Path(self.tmp.name)
        self.remote = t / "remote.git"
        git("init", "--bare", "-q", str(self.remote))
        self.url = self.remote.as_uri()
        self.checkout = t / "checkout"                       # stands in for the actions/checkout working copy
        git("init", "-q", str(self.checkout))
        self.env = {**os.environ, "GITHUB_REPOSITORY": "o/r", "GH_TOKEN": TOKEN, "REMOTE_URL": self.url,
                    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}

    def tearDown(self):
        self.tmp.cleanup()

    def tree(self, name, seq, text="v1"):
        d = self.t / name
        shutil.rmtree(d, ignore_errors=True)
        if name.startswith("corpus"):
            write(d, {"index.json": json.dumps({"seq": seq}), "plugins/a/alpha.jsonl.gz": text})
        else:
            write(d, {"manifest.json": json.dumps({"seq": seq}), "repos.json": text})
        return d

    def sh(self, script, *args, env=None, cwd=None):
        return subprocess.run([BASH, str(ROOT / "scripts" / script), *[str(a) for a in args]], cwd=cwd or self.checkout,
                              env={**self.env, **(env or {})}, capture_output=True, text=True)

    def publish(self, corpus, data, base_c="", base_d=""):
        return self.sh("ci-publish.sh", corpus.as_posix(), data.as_posix(), env={"BASE_CORPUS": base_c, "BASE_DATA": base_d})

    def head(self, b):
        return git("rev-parse", f"refs/heads/{b}", cwd=self.remote, check=False)

    def show(self, b, path):
        return git("show", f"{b}:{path}", cwd=self.remote)

    def test_first_publish_makes_single_commit_branches(self):
        r = self.publish(self.tree("corpus", 1), self.tree("data", 1))
        self.assertEqual(r.returncode, 0, r.stderr)
        for b in ("corpus", "data"):
            self.assertEqual(git("rev-list", "--count", f"refs/heads/{b}", cwd=self.remote), "1")
        self.assertEqual(self.show("data", "manifest.json"), json.dumps({"seq": 1}))
        self.assertEqual(self.show("corpus", "plugins/a/alpha.jsonl.gz"), "v1")
        self.assertIn("published seq 1", r.stdout)

    def test_second_publish_replaces_history_instead_of_growing_it(self):
        self.publish(self.tree("corpus", 1), self.tree("data", 1))
        c, d = self.head("corpus"), self.head("data")
        r = self.publish(self.tree("corpus", 2, "v2"), self.tree("data", 2, "r2"), c, d)
        self.assertEqual(r.returncode, 0, r.stderr)
        for b in ("corpus", "data"):
            self.assertEqual(git("rev-list", "--count", f"refs/heads/{b}", cwd=self.remote), "1")
        self.assertEqual(self.show("corpus", "plugins/a/alpha.jsonl.gz"), "v2")
        self.assertEqual(self.show("data", "repos.json"), "r2")
        self.assertNotEqual((self.head("corpus"), self.head("data")), (c, d))

    def test_removed_files_do_not_survive_into_the_next_snapshot(self):
        self.publish(self.tree("corpus", 1), self.tree("data", 1))
        c, d = self.head("corpus"), self.head("data")
        corpus = self.tree("corpus", 2)
        (corpus / "plugins" / "a" / "alpha.jsonl.gz").unlink()
        self.assertEqual(self.publish(corpus, self.tree("data", 2), c, d).returncode, 0)
        self.assertNotIn("alpha", git("ls-tree", "-r", "--name-only", "refs/heads/corpus", cwd=self.remote))

    def test_a_branch_that_moved_meanwhile_stops_the_push_and_changes_nothing(self):
        """Atomic + lease: the data lease is stale, so the corpus branch (whose lease is fine) must not move either."""
        self.publish(self.tree("corpus", 1), self.tree("data", 1))
        c, d = self.head("corpus"), self.head("data")
        self.assertEqual(self.publish(self.tree("corpus", 2, "v2"), self.tree("data", 2, "r2"), c, d).returncode, 0)
        c2, d2 = self.head("corpus"), self.head("data")
        r = self.publish(self.tree("corpus", 3, "v3"), self.tree("data", 3, "r3"), base_c=c2, base_d=d)   # d is stale
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual((self.head("corpus"), self.head("data")), (c2, d2))

    def test_token_never_appears_in_output(self):
        r = self.publish(self.tree("corpus", 1), self.tree("data", 1))
        b64 = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
        self.assertIn(f"::add-mask::{b64}", r.stdout)          # the runner is told to mask the header value
        blob = "\n".join(l for l in (r.stdout + r.stderr).splitlines() if not l.startswith("::add-mask::"))
        self.assertNotIn(TOKEN, blob)
        self.assertNotIn(b64, blob)

    def test_restore_returns_the_published_trees_and_the_heads(self):
        self.publish(self.tree("corpus", 1), self.tree("data", 1))
        out = self.t / "gh_output"
        fresh = self.t / "runner"
        git("init", "-q", str(fresh))
        r = self.sh("ci-restore.sh", (self.t / "w" / "state").as_posix(), (self.t / "w" / "corpus").as_posix(),
                    (self.t / "w" / "data").as_posix(), env={"GITHUB_OUTPUT": out.as_posix()}, cwd=fresh)
        self.assertEqual(r.returncode, 0, r.stderr)
        for d in ("state", "data"):
            self.assertEqual((self.t / "w" / d / "manifest.json").read_text(), json.dumps({"seq": 1}))
        self.assertEqual((self.t / "w" / "corpus" / "plugins" / "a" / "alpha.jsonl.gz").read_text(), "v1")
        lines = dict(l.split("=", 1) for l in out.read_text().splitlines())
        self.assertEqual(lines, {"base_data": self.head("data"), "base_corpus": self.head("corpus")})

    def test_bytes_survive_a_machine_with_autocrlf_on(self):
        """A Windows git (core.autocrlf=true) must neither store nor export CRs: every manifest hash depends on exact bytes."""
        cfg = self.t / "gitconfig-crlf"
        cfg.write_text("[core]\n\tautocrlf = true\n", encoding="utf-8")
        self.env["GIT_CONFIG_GLOBAL"] = str(cfg)
        data = self.tree("data", 1, "line one\nline two\n")
        self.assertEqual(self.publish(self.tree("corpus", 1), data).returncode, 0)
        fresh = self.t / "runner"
        git("init", "-q", str(fresh))
        r = self.sh("ci-restore.sh", *[(self.t / "w" / d).as_posix() for d in ("state", "corpus", "data")], cwd=fresh)
        self.assertEqual(r.returncode, 0, r.stderr)
        for d in ("state", "data"):
            self.assertEqual((self.t / "w" / d / "repos.json").read_bytes(), b"line one\nline two\n")

    def test_restore_refuses_to_start_from_nothing(self):
        fresh = self.t / "runner"
        git("init", "-q", str(fresh))
        r = self.sh("ci-restore.sh", (self.t / "w" / "s").as_posix(), (self.t / "w" / "c").as_posix(), (self.t / "w" / "d").as_posix(), cwd=fresh)
        self.assertEqual(r.returncode, 2)
        self.assertIn("GUARD", r.stderr)
        self.assertFalse((self.t / "w" / "s").exists())


if __name__ == "__main__":
    unittest.main()
