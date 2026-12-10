import gzip, hashlib, json, os, sys, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..")))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..", "..", "deploy", "vps", "ingest")))
import provenance as P
import provstore as PS

sha = lambda t: hashlib.sha256(t.encode("utf-8")).hexdigest()


class DocClass(unittest.TestCase):
    def test_classes(self):
        for path, want in [("README.md", "user"), ("docs/settings/appearance.md", "user"), ("CHANGELOG.md", "release"),
                           ("docs/release-notes/1.2.md", "release"), ("docs/releases.md", "release"), ("CONTRIBUTING.md", "developer"),
                           ("docs/development/setup.md", "developer"), ("docs/architecture/overview.md", "developer"),
                           ("LICENSE.md", "meta"), ("CODE_OF_CONDUCT.md", "meta"), ("docs/release-process.md", "developer"),
                           ("docs\\guide\\usage.md", "user")]:
            self.assertEqual(P.doc_class(path), want, path)

    def test_meta_wins_over_dev_dir(self):
        self.assertEqual(P.doc_class("docs/development/LICENSE.md"), "meta")


class Aliases(unittest.TestCase):
    def test_kinds_and_dedupe(self):
        a = P.aliases({"name": "Task Notes", "repo": "o/tasknotes", "canonical": "o/tasknotes"}, "tasknotes")
        self.assertEqual([k for k, _ in a], ["id", "name", "repo", "repo_name"])
        self.assertEqual(len({(k, P.norm_alias(x)) for k, x in a}), len(a))

    def test_renamed_repo_has_both(self):
        a = dict((x, k) for k, x in P.aliases({"name": "N", "repo": "old/n", "canonical": "new/n2"}, "n"))
        self.assertIn("old/n", a)
        self.assertIn("new/n2", a)

    def test_empty_entry(self):
        self.assertEqual(P.aliases({}, "x"), [("id", "x")])

    def test_norm(self):
        self.assertEqual(P.norm_alias(" Task-Notes! "), "tasknotes")
        self.assertEqual(P.norm_alias(None), "")


RAW = """# Title

Intro line that is long enough to match.

## Settings

- **Alpha option** controls the alpha behaviour of the plugin
- **Beta option** controls the beta behaviour of the plugin

```
# not a heading inside fence
```

## Other

Closing paragraph with sufficient length here.
"""


class Locate(unittest.TestCase):
    def test_verified_range(self):
        ch = [{"heading": ["Title", "Settings"], "text": "- **Alpha option** controls the alpha behaviour of the plugin\n"
                                                         "- **Beta option** controls the beta behaviour of the plugin"}]
        r = P.locate_lines(RAW, ch)[0]
        self.assertTrue(r["lines_verified"])
        self.assertEqual((r["line_start"], r["line_end"], r["heading_line"]), (7, 8, 5))

    def test_unverifiable_text_gets_no_range(self):
        ch = [{"heading": ["Settings"], "text": "completely rewritten flattened table content that is absent from source"}]
        r = P.locate_lines(RAW, ch)[0]
        self.assertFalse(r["lines_verified"])
        self.assertIsNone(r["line_start"])
        self.assertEqual(r["heading_line"], 5)

    def test_fenced_hash_is_not_a_heading(self):
        ch = [{"heading": ["not a heading inside fence"], "text": "x"}]
        self.assertIsNone(P.locate_lines(RAW, ch)[0]["heading_line"])

    def test_low_coverage_rejected(self):
        # first and last lines exist, middle lines do not -> coverage < 0.8, no range
        text = ("Intro line that is long enough to match.\nfabricated middle line one here\nfabricated middle line two here\n"
                "fabricated middle line three here\nClosing paragraph with sufficient length here.")
        r = P.locate_lines(RAW, [{"heading": [], "text": text}])[0]
        self.assertFalse(r["lines_verified"])

    def test_monotonic_cursor_for_repeated_lines(self):
        raw = "# A\n\nrepeated line of text here\n\n# B\n\nrepeated line of text here\n"
        chs = [{"heading": ["A"], "text": "repeated line of text here"}, {"heading": ["B"], "text": "repeated line of text here"}]
        a, b = P.locate_lines(raw, chs)
        self.assertEqual((a["line_start"], b["line_start"]), (3, 7))


def mk_inv(pid, files):
    return {"v": P.INVENTORY_VERSION, "plugin": pid, "files": files, "source": {"repo": "o/" + pid, "has_docs": True, "docs_commit": "abc",
            "retrieved_at": "2026-01-01T00:00:00Z", "retrieved_basis": "file_mtime", "limits": P.LIMITS}}


def inv_file(path, chunks, ord_=0, source="docs"):
    kept = sum(1 for c in chunks if c["keep"])
    return {"path": path, "source": source, "file_ord": ord_, "doc_class": P.doc_class(path), "title": "T", "chars": 10, "lines": 3,
            "raw_sha256": "r", "truncated": False, "chunks_total": len(chunks), "chunks_indexed": kept,
            "excluded": {c["reason"]: 1 for c in chunks if not c["keep"]}, "chunks": chunks}


def ic(n, text, keep=True, reason=None):
    return {"n": n, "heading": ["H"], "kind": "content", "keep": keep, "reason": reason, "chars": len(text), "sha": sha(text),
            "hl": 1, "ls": 2, "le": 3, "lv": True}


def cc(path, n, text, src="docs"):
    return {"path": path, "n": n, "src": src, "heading": ["H"], "text": text}


class BuildRows(unittest.TestCase):
    def setUp(self):
        self.chunks = [cc("a.md", 0, "alpha text"), cc("a.md", 2, "gamma text"), cc("b.md", 0, "bravo text")]
        self.inv = mk_inv("p", [inv_file("a.md", [ic(0, "alpha text"), ic(1, "tiny", False, "short"), ic(2, "gamma text")], 0),
                                inv_file("b.md", [ic(0, "bravo text")], 1),
                                inv_file("c.md", [ic(0, "dropped", False, "install")], 2)])

    def rows(self, inv=None, chunks=None):
        return PS.build_rows("p", chunks or self.chunks, inv or self.inv, {"name": "P", "repo": "o/p"})

    def test_one_link_per_chunk_in_ord_order(self):
        _, _, files, rc, _ = self.rows()
        self.assertEqual([c["ord"] for c in rc], [1, 2, 3])
        self.assertEqual([(c["path"], c["n"]) for c in rc], [("a.md", 0), ("a.md", 2), ("b.md", 0)])

    def test_file_status_and_excluded(self):
        _, _, files, _, ex = self.rows()
        st = {f["path"]: (f["embed_status"], f["chunks_indexed"], f["chunks_total"]) for f in files}
        self.assertEqual(st, {"a.md": ("partial", 2, 3), "b.md": ("indexed", 1, 1), "c.md": ("excluded", 0, 1)})
        self.assertEqual(sorted((e["path"], e["n"], e["reason"]) for e in ex), [("a.md", 1, "short"), ("c.md", 0, "install")])
        self.assertTrue(all("text" not in e for e in ex))      # excluded text is never carried

    def test_lines_only_from_hash_matching_chunk(self):
        chunks = [cc("a.md", 0, "alpha text CHANGED"), cc("a.md", 2, "gamma text"), cc("b.md", 0, "bravo text")]
        _, _, _, rc, _ = self.rows(chunks=chunks)
        self.assertFalse(rc[0]["lines_verified"])
        self.assertIsNone(rc[0]["line_start"])
        self.assertTrue(rc[1]["lines_verified"])
        self.assertEqual((rc[1]["line_start"], rc[1]["line_end"]), (2, 3))

    def test_no_inventory_still_links_every_chunk(self):
        plug, al, files, rc, ex = PS.build_rows("p", self.chunks, None, {"name": "P"})
        self.assertEqual(len(rc), 3)
        self.assertEqual({f["embed_status"] for f in files}, {"unknown"})
        self.assertEqual(ex, [])
        self.assertTrue(all(c["line_start"] is None for c in rc))
        self.assertTrue(any(f["file_ord"] >= 10_000 for f in files))

    def test_chunk_file_missing_from_inventory_is_added(self):
        chunks = self.chunks + [cc("zz.md", 0, "zed text")]
        _, _, files, rc, _ = self.rows(chunks=chunks)
        self.assertIn("zz.md", [f["path"] for f in files])
        self.assertEqual(len(rc), 4)

    def test_nul_stripped_in_heading_and_hash(self):
        chunks = [cc("a.md", 0, "alpha\x00 text")]
        chunks[0]["heading"] = ["H\x00"]
        inv = mk_inv("p", [inv_file("a.md", [ic(0, "alpha text")])])
        _, _, _, rc, _ = PS.build_rows("p", chunks, inv, {})
        self.assertEqual(rc[0]["heading"], ["H"])
        self.assertTrue(rc[0]["lines_verified"])

    def test_deterministic(self):
        self.assertEqual(self.rows(), self.rows())


class Status(unittest.TestCase):
    def test_statuses(self):
        inv = mk_inv("p", [inv_file("a.md", [ic(0, "alpha"), ic(1, "x", False, "short")])])
        self.assertEqual(PS.status_for(inv, [cc("a.md", 0, "alpha")]), "verified")
        self.assertEqual(PS.status_for(inv, [cc("a.md", 0, "alpha2")]), "unverified")
        self.assertEqual(PS.status_for(inv, []), "unverified")
        self.assertEqual(PS.status_for(None, [cc("a.md", 0, "alpha")]), "absent")


class ReadInventory(unittest.TestCase):
    def test_roundtrip_and_mismatch(self):
        with tempfile.TemporaryDirectory() as d:
            inv = mk_inv("tasknotes", [])
            os.makedirs(os.path.join(d, "t"))
            raw = json.dumps(inv).encode()
            open(os.path.join(d, "t", "tasknotes.json.gz"), "wb").write(gzip.compress(raw))
            got, h = PS.read_inventory(d, "tasknotes")
            self.assertEqual(got["plugin"], "tasknotes")
            self.assertEqual(h, hashlib.sha256(raw).hexdigest())
            self.assertEqual(PS.read_inventory(d, "missing"), (None, None))
            self.assertEqual(PS.read_inventory(None, "x"), (None, None))
            bad = dict(inv, v=99)
            open(os.path.join(d, "t", "tasknotes.json.gz"), "wb").write(gzip.compress(json.dumps(bad).encode()))
            with self.assertRaises(ValueError):
                PS.read_inventory(d, "tasknotes")


class FakeCopy:
    def __init__(self, log, sql): self.log, self.sql = log, sql
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def write_row(self, row): self.log.append(("row", self.sql.split()[1], row))


class FakeCur:
    def __init__(self): self.log = []; self.ids = {}
    def execute(self, sql, params=None):
        self.log.append(("sql", " ".join(sql.split())[:40]))
        if sql.lstrip().startswith("SELECT path, file_id"):
            self.paths = [r[1] for r in self.log if r[0] == "row" and r[1] == "doc_files"]
            return type("R", (), {"fetchall": lambda s, _p=sorted({r[2][1] for r in self.log if r[0] == "row" and r[1] == "doc_files"}): [(p, i + 1) for i, p in enumerate(_p)]})()
        return self
    def copy(self, sql): return FakeCopy(self.log, sql)


class WriteOrder(unittest.TestCase):
    def test_replaces_before_insert_and_counts(self):
        chunks = [cc("a.md", 0, "alpha text"), cc("b.md", 0, "bravo text")]
        inv = mk_inv("p", [inv_file("a.md", [ic(0, "alpha text")], 0), inv_file("b.md", [ic(0, "bravo text")], 1)])
        cur = FakeCur()
        res = PS.write(cur, "p", chunks, inv, "sha", {"name": "P", "repo": "o/p"})
        self.assertEqual(res, {"files": 2, "chunks": 2, "excluded": 0, "status": "verified"})
        sqls = [x[1] for x in cur.log if x[0] == "sql"]
        self.assertTrue(sqls[0].startswith("DELETE FROM doc_files") and sqls[1].startswith("DELETE FROM plugin_alias"))
        self.assertEqual(sum(1 for x in cur.log if x[0] == "row" and x[1] == "chunk_source"), 2)
        # again with the same input: same statements and rows (replace-as-a-unit => idempotent)
        cur2 = FakeCur()
        PS.write(cur2, "p", chunks, inv, "sha", {"name": "P", "repo": "o/p"})
        self.assertEqual(cur.log, cur2.log)


if __name__ == "__main__":
    unittest.main()
