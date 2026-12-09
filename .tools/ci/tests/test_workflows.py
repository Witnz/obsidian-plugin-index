"""Security invariants of the workflows, checked structurally so a careless edit cannot quietly weaken them."""
import json, os, re, sys, unittest

try:
    import yaml
except ImportError:                                           # pyyaml is installed by ci.yml; locally it may be absent
    yaml = None

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
WF = os.path.join(ROOT, ".github", "workflows")


def load(name):
    with open(os.path.join(WF, name), encoding="utf-8") as f:
        return yaml.safe_load(f)


def steps(wf):
    for jname, job in wf["jobs"].items():
        for s in job.get("steps", []):
            yield jname, s


@unittest.skipUnless(yaml, "pyyaml not installed")
class Workflows(unittest.TestCase):
    names = sorted(f for f in os.listdir(WF) if f.endswith(".yml")) if os.path.isdir(WF) else []

    def test_workflows_exist(self):
        self.assertIn("refresh.yml", self.names)
        self.assertIn("ci.yml", self.names)

    def test_every_action_is_pinned_to_a_commit(self):
        for n in self.names:
            for j, s in steps(load(n)):
                if "uses" in s:
                    self.assertRegex(s["uses"], r"^[\w./-]+@[0-9a-f]{40}$", f"{n}/{j}: {s['uses']}")

    def test_no_pull_request_target(self):
        for n in self.names:
            self.assertNotIn("pull_request_target", open(os.path.join(WF, n), encoding="utf-8").read(), n)

    def test_default_token_is_read_only_and_jobs_are_bounded(self):
        for n in self.names:
            wf = load(n)
            self.assertEqual(wf.get("permissions"), {"contents": "read"}, n)
            for j, job in wf["jobs"].items():
                self.assertIn("timeout-minutes", job, f"{n}/{j}")

    def test_no_expression_is_ever_interpolated_into_a_shell_script(self):
        """Dispatch inputs and event data reach scripts only through env: otherwise they are shell injection."""
        for n in self.names:
            for j, s in steps(load(n)):
                self.assertNotIn("${{", s.get("run", ""), f"{n}/{j}/{s.get('name')}")

    def test_checkout_never_persists_credentials(self):
        for n in self.names:
            for j, s in steps(load(n)):
                if s.get("uses", "").startswith("actions/checkout@"):
                    self.assertIs(s.get("with", {}).get("persist-credentials"), False, f"{n}/{j}")

    def test_publish_job_has_write_access_but_no_gateway_secrets(self):
        wf = load("refresh.yml")
        pub = wf["jobs"]["publish"]
        self.assertEqual(pub["permissions"], {"contents": "write"})
        self.assertNotIn("secrets.", json.dumps(pub))
        self.assertNotIn("permissions", {k for k in wf["jobs"]["build"]})         # build keeps the read-only default

    def test_only_publish_and_keepalive_get_more_than_read(self):
        for n in self.names:
            for j, job in load(n)["jobs"].items():
                if "permissions" in job:
                    self.assertIn(f"{n}:{j}", {"refresh.yml:publish", "refresh.yml:keepalive"})

    def test_secrets_are_scoped_to_the_steps_that_need_them(self):
        wf = load("refresh.yml")
        users = {s.get("name") or s.get("id") for j, s in steps(wf) if "secrets." in json.dumps(s)}
        self.assertEqual(users, {"Refresh (plan, fetch, clean, cards, assemble)", "Publish gate (secrets, personal strings, dataset invariants)"})
        for j, job in wf["jobs"].items():
            self.assertNotIn("secrets.", json.dumps({k: v for k, v in job.items() if k != "steps"}), f"{j}: job-level secret")

    def test_refresh_is_serialised_and_can_be_dry_run(self):
        wf = load("refresh.yml")
        self.assertEqual(wf["concurrency"]["cancel-in-progress"], False)
        on = wf.get("on") or wf.get(True)
        self.assertIn("schedule", on)
        self.assertIs(on["workflow_dispatch"]["inputs"]["dry_run"]["default"], True)
        self.assertIn("!inputs.dry_run", wf["jobs"]["publish"]["if"])

    def test_scripts_referenced_by_workflows_exist(self):
        for n in self.names:
            for j, s in steps(load(n)):
                for p in re.findall(r"(?<![\w/.-])((?:scripts|\.tools)/[\w./-]+\.(?:sh|py))", s.get("run", "")):
                    self.assertTrue(os.path.exists(os.path.join(ROOT, p)), f"{n}/{j}: {p}")

    def test_pinned_tool_checksums_look_like_sha256(self):
        for n in self.names:
            for h in re.findall(r"echo \"([0-9a-f]+)  ", open(os.path.join(WF, n), encoding="utf-8").read()):
                self.assertEqual(len(h), 64, n)


if __name__ == "__main__":
    unittest.main()
