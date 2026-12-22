import subprocess
import tempfile
import unittest
from pathlib import Path

from upgrade_git_index import blobs, changes, git, join_rows, tree


class IndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = root = Path(self.tmp.name)
        git(root, "init", "--quiet")
        self.base = git(root, "write-tree").decode().strip()
        (root / "a b").write_bytes(b"example\n")
        git(root, "add", "--", "a b")
        self.target = git(root, "write-tree").decode().strip()

    def test_batch(self):
        self.assertEqual({"a b": "A"}, changes(self.root, self.base, self.target))
        oid = tree(self.root, self.target)["a b"]
        self.assertEqual(b"example\n", blobs(self.root, [oid])[oid])
        with self.assertRaises((ValueError, subprocess.CalledProcessError)):
            blobs(self.root, [self.target])

    def test_exact_relation(self):
        m, r = self.root / "map", self.root / "rows"
        m.write_text("a|other\tb|c\n")
        r.write_text("a b\tA\tkeep\tA\tcustom-test\t@absent\tbad\ta\tc\tv\tr\n")
        self.assertTrue(next(join_rows(self.root, self.base, self.target, r, m)).endswith("\tA\tTrue"))
        r.write_text(r.read_text().replace("\ta\tc\t", "\ta\tb|c\t"))
        self.assertTrue(next(join_rows(self.root, self.base, self.target, r, m)).endswith("\tA\tTrue"))
        m.write_text("aa\tc\n")
        self.assertTrue(next(join_rows(self.root, self.base, self.target, r, m)).endswith("\tA\tFalse"))
