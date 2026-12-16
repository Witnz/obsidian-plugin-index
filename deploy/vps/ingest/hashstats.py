"""Per-ingest hash statistics (log only; nothing here writes to the database). Standard library only.

For every plugin that ingest reloads, compare the chunk hashes it had before with the hashes it is about to have:
  reused  = rows whose hash was already there (same text, so the existing vector is still valid),
  new     = rows whose hash was not (needs a vector unless some other chunk already has one),
  removed = rows that disappear (their vectors stay behind as orphans on purpose).
"""
from collections import Counter


def delta(old, new):
    o, n = Counter(old), Counter(new)
    reused = sum(min(o[h], c) for h, c in n.items())
    return {"rows": len(new), "reused": reused, "new": len(new) - reused, "removed": len(old) - reused,
            "new_hashes": set(n) - set(o), "removed_hashes": set(o) - set(n)}


class Totals:
    def __init__(self):
        self.plugins = self.rows = self.reused = self.new = self.removed = 0
        self.new_hashes, self.removed_hashes = set(), set()

    def add(self, old, new):
        d = delta(old, new)
        self.plugins += 1
        self.rows += d["rows"]
        self.reused += d["reused"]
        self.new += d["new"]
        self.removed += d["removed"]
        self.new_hashes |= d["new_hashes"]
        self.removed_hashes |= d["removed_hashes"]
        return d

    def summary(self, count_embedded=None):
        """count_embedded(list_of_hashes) -> how many already have a vector (one query); optional."""
        gone = self.removed_hashes - self.new_hashes          # a hash that merely moved to another plugin is not removed
        s = (f"hashes: {self.plugins} plugins reloaded, {self.rows} rows: {self.reused} reused, {self.new} new "
             f"({len(self.new_hashes)} distinct), {self.removed} removed ({len(gone)} distinct, vectors kept as orphans)")
        if count_embedded is not None and self.new_hashes:
            have = count_embedded(sorted(self.new_hashes))
            s += f"; of the {len(self.new_hashes)} new distinct hashes {have} already have a vector, {len(self.new_hashes) - have} need one"
        return s
