import json, os, subprocess, sys, tempfile, time, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
CI = os.path.join(HERE, "..")
sys.path.insert(0, CI)
sys.path.insert(0, os.path.join(CI, ".."))
import plan_delta as pd

NOW = 1_800_000_000
ISO = "%Y-%m-%dT%H:%M:%SZ"
CFG = {"force": False, "allow_large": False, "min_changes": 5, "min_interval_hours": 48.0,
       "max_per_run": 150, "max_wait_days": 14.0, "state_loss_frac": 0.15}


def reg(n=200):
    return [{"id": f"p{i}", "repo": f"o/p{i}", "name": f"P{i}", "author": "a", "description": f"d{i}"} for i in range(n)]


def stats(n=200, bump=()):
    return {f"p{i}": {"downloads": 1000 - i, "updated": 1000 + (500 if i in bump else 0)} for i in range(n)}


def ago(hours):
    return time.strftime(ISO, time.gmtime(NOW - hours * 3600))


def run(new_reg=None, new_stats=None, state=None, cfg=None, site=None, ids=None, old_reg=None, old_stats=None):
    return pd.plan(reg() if old_reg is None else old_reg, new_reg or reg(), stats() if old_stats is None else old_stats,
                   new_stats or stats(), state or {"last_published_at": ago(100)}, {**CFG, **(cfg or {})},
                   site=site, ids=ids, now=NOW)


class Plan(unittest.TestCase):
    def test_no_changes(self):
        p = run()
        self.assertFalse(p["go"])
        self.assertEqual(p["reason"], "no changes")

    def test_threshold_met_orders_by_popularity(self):
        p = run(new_stats=stats(bump={10, 11, 12, 13, 14}))
        self.assertTrue(p["go"])
        self.assertEqual(p["ids"], ["p10", "p11", "p12", "p13", "p14"])      # downloads descend with index

    def test_installations_beat_downloads(self):
        p = run(new_stats=stats(bump={10, 11, 12, 13, 14}), site={"p14": {"installations": 10 ** 6}})
        self.assertEqual(p["ids"][0], "p14")

    def test_below_threshold(self):
        p = run(new_stats=stats(bump={1, 2}))
        self.assertFalse(p["go"])
        self.assertIn("< 5", p["reason"])
        self.assertEqual(p["ids"], [])

    def test_interval_not_elapsed(self):
        p = run(new_stats=stats(bump=set(range(10))), state={"last_published_at": ago(10)})
        self.assertFalse(p["go"])
        self.assertIn("h ago", p["reason"])

    def test_force_bypasses_threshold_and_interval(self):
        p = run(new_stats=stats(bump={1}), state={"last_published_at": ago(1)}, cfg={"force": True})
        self.assertTrue(p["go"])
        self.assertEqual(p["ids"], ["p1"])

    def test_max_wait_releases_a_small_batch(self):
        p = run(new_stats=stats(bump={1, 2}), state={"last_published_at": ago(24 * 20)})
        self.assertTrue(p["go"])
        self.assertIn("days ago", p["reason"])

    def test_never_published_is_not_blocked_by_interval(self):
        p = run(new_stats=stats(bump=set(range(6))), state={})
        self.assertTrue(p["go"])

    def test_bounded_queue(self):
        p = run(new_stats=stats(bump=set(range(20))), cfg={"max_per_run": 8})
        self.assertEqual(len(p["ids"]), 8)
        self.assertEqual(len(p["pending"]), 12)
        self.assertEqual(p["ids"], [f"p{i}" for i in range(8)])
        self.assertFalse(set(p["ids"]) & set(p["pending"]))

    def test_pending_carried_and_delisted_pending_dropped(self):
        nr = [e for e in reg() if e["id"] != "p50"]
        p = run(new_reg=nr, state={"last_published_at": ago(100), "pending": ["p3", "p4", "p5", "p6", "p7", "p50"]})
        self.assertTrue(p["go"])
        self.assertEqual(set(p["ids"]), {"p3", "p4", "p5", "p6", "p7"})
        self.assertEqual(p["removed"], ["p50"])

    def test_added_and_meta_changed(self):
        nr = reg() + [{"id": "new1", "repo": "o/new1", "name": "N", "author": "a", "description": "x"}]
        nr[5] = {**nr[5], "description": "edited"}
        p = run(new_reg=nr, new_stats=stats(bump={9}) | {"new1": {"downloads": 1, "updated": 5}})
        self.assertEqual(p["added"], ["new1"])
        self.assertEqual(p["meta_changed"], ["p5"])
        self.assertEqual(p["updated"], ["p9"])

    def test_snapshot_missing_fails_loudly(self):
        with self.assertRaises(pd.Guard):
            run(old_reg=[], old_stats={})

    def test_state_loss_guard_and_override(self):
        s = {f"p{i}": {"downloads": 1, "updated": 1} for i in range(200)}           # every `updated` differs from the snapshot
        with self.assertRaises(pd.Guard):
            run(new_stats=stats(bump=set(range(50))))                               # 25% of the catalog
        p = run(new_stats=stats(bump=set(range(50))), cfg={"allow_large": True, "max_per_run": 20})
        self.assertEqual(len(p["ids"]), 20)
        self.assertEqual(len(p["pending"]), 30)
        self.assertEqual(s["p0"]["updated"], 1)

    def test_upstream_shrink_guard(self):
        with self.assertRaises(pd.Guard):
            run(new_reg=reg()[:150])
        with self.assertRaises(pd.Guard):
            run(new_reg=reg()[:50])

    def test_ids_mode(self):
        p = run(ids=["p1", "p2"], old_reg=[], old_stats={})
        self.assertTrue(p["go"])
        self.assertEqual(p["ids"], ["p1", "p2"])
        for bad in (["p1", "no-such"], ["p1; rm -rf /"], ["../x"]):
            with self.assertRaises(pd.Guard):
                run(ids=bad)

    def test_unsafe_registry_ids_never_become_candidates(self):
        new_reg = reg() + [{"id": "../evil", "repo": "o/e", "name": "E", "author": "a", "description": "d"},
                           {"id": "good-new", "repo": "o/g", "name": "G", "author": "a", "description": "d"}]
        new_stats = stats(bump=set(range(6)))
        new_stats.update({"../evil": {"downloads": 1, "updated": 1}, "good-new": {"downloads": 1, "updated": 1}})
        p = run(new_reg=new_reg, new_stats=new_stats)
        self.assertTrue(p["go"])
        self.assertIn("good-new", p["ids"] + p["pending"])
        self.assertNotIn("../evil", p["ids"] + p["pending"])

    def test_ids_mode_keeps_everything_else_queued(self):
        """refresh.py advances the snapshot after an ids run: other changes and the old backlog must not be lost."""
        new_reg = reg() + [{"id": "fresh", "repo": "o/fresh", "name": "F", "author": "a", "description": "d"}]
        new_stats = stats(bump={10, 11, 12})
        new_stats["fresh"] = {"downloads": 5, "updated": 1}
        p = run(ids=["p10", "p1"], new_reg=new_reg, new_stats=new_stats, state={"pending": ["p50", "p10", "gone"]})
        self.assertEqual(p["mode"], "ids")
        self.assertEqual(p["ids"], ["p10", "p1"])
        self.assertEqual(sorted(p["pending"]), ["fresh", "p11", "p12", "p50"])      # p10 is in the batch, "gone" left the registry
        self.assertEqual(p["pending"][-1], "fresh")                                 # still ordered by popularity
        self.assertEqual(p["counts"], {"batch": 2, "queued": 4})


class Cli(unittest.TestCase):
    def test_end_to_end_does_not_touch_the_snapshot(self):
        with tempfile.TemporaryDirectory() as d:
            data = os.path.join(d, "data")
            os.makedirs(data)
            json.dump(reg(), open(os.path.join(data, "registry.json"), "w"))
            json.dump(stats(), open(os.path.join(data, "stats.json"), "w"))
            json.dump({"ci": {"last_published_at": ago(24 * 100)}}, open(os.path.join(data, "state.json"), "w"))
            json.dump(reg(), open(os.path.join(d, "new_reg.json"), "w"))
            raw = {k: {"downloads": v["downloads"], "updated": v["updated"] + (7 if k in ("p1", "p2", "p3", "p4", "p5") else 0)}
                   for k, v in stats().items()}
            json.dump(raw, open(os.path.join(d, "new_stats.json"), "w"))
            before = open(os.path.join(data, "stats.json"), "rb").read()
            out = os.path.join(d, "plan.json")
            gh = os.path.join(d, "gh_output")
            r = subprocess.run([sys.executable, os.path.join(CI, "plan_delta.py"), "--out", out,
                                "--registry-file", os.path.join(d, "new_reg.json"), "--stats-file", os.path.join(d, "new_stats.json")],
                               env={**os.environ, "PLUGINS_DATA": data, "GITHUB_OUTPUT": gh, "MIN_CHANGES": "", "MAX_PER_RUN": "3"},
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            p = json.load(open(out))
            self.assertTrue(p["go"])
            self.assertEqual(len(p["ids"]), 3)
            self.assertEqual(len(p["pending"]), 2)
            self.assertTrue(os.path.exists(os.path.join(data, "next", "registry.json")))
            self.assertEqual(open(os.path.join(data, "stats.json"), "rb").read(), before)   # snapshot untouched
            self.assertEqual(open(gh).read(), "go=true\ncount=3\n")

    def test_guard_exit_code(self):
        with tempfile.TemporaryDirectory() as d:
            data = os.path.join(d, "data")
            os.makedirs(data)                                                        # no snapshot at all
            json.dump(reg(), open(os.path.join(d, "r.json"), "w"))
            json.dump(stats(), open(os.path.join(d, "s.json"), "w"))
            r = subprocess.run([sys.executable, os.path.join(CI, "plan_delta.py"), "--out", os.path.join(d, "p.json"),
                                "--registry-file", os.path.join(d, "r.json"), "--stats-file", os.path.join(d, "s.json")],
                               env={**os.environ, "PLUGINS_DATA": data}, capture_output=True, text=True)
            self.assertEqual(r.returncode, 2)
            self.assertIn("GUARD", r.stderr)
            self.assertFalse(os.path.exists(os.path.join(d, "p.json")))


if __name__ == "__main__":
    unittest.main()
