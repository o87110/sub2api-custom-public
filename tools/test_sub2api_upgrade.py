import unittest
from unittest.mock import patch

import sub2api_upgrade as u
from upgrade_bridges import signature


class UpgradeTests(unittest.TestCase):
    def test_version(self):
        self.assertGreater(u.version("v0.2.10"), u.version("v0.2.9"))
        for tag in ("v0.0.1-beta", "v0.2.01", "v1.2.3/..", "--upload-pack", "v1.2.3-custom.1"):
            with self.assertRaises(ValueError):
                u.version(tag)

    def test_checkpoint_invalidation(self):
        saved = {key: "a" for key in ("B", "U", "M", "official_oid", "policy", "head", "branch", "sequence", "C")}
        self.assertTrue(u.checkpoint_valid(saved, saved))
        for key in saved:
            self.assertFalse(u.checkpoint_valid(saved, {**saved, key: "b"}))

    @patch.object(u, "tree", return_value={})
    def test_conflict_holds_database_gate(self, _tree):
        with patch.object(u, "db_manifest", return_value=["A\tmigration.sql"]):
            report = u.database("a", "b", "m", None)
            self.assertEqual("review_required", report["state"])
            self.assertTrue(report["pending_candidate"])
            self.assertIsNone(report["fingerprint"])
        with patch.object(u, "db_manifest", return_value=[]):
            self.assertEqual("pending_candidate", u.database("a", "b", "m", None)["state"])
            self.assertEqual("unchanged", u.database("a", "b", "m", "c")["state"])

    def test_missing_release_and_dependency_change(self):
        info = {"old": "v1.2.0", "B": "a", "sequence": {"v1.2.2": ("y", "c")}}
        self.assertTrue(u.cumulative(info))
        info["sequence"] = {"v1.2.1": ("x", "b"), **info["sequence"]}
        with patch.object(u, "changes", side_effect=[{"backend/go.sum": "M"}, {}]), patch.object(u, "db_manifest", return_value=[]):
            self.assertEqual(["v1.2.1: control/toolchain"], u.cumulative(info))

    def test_rebind_requires_exact_review(self):
        with patch.object(u, "db_manifest", return_value=[]), patch.object(u, "tree", side_effect=[
                {u.EXCEPTIONS: "a"}, {u.EXCEPTIONS: "b"}, {u.EXCEPTIONS: "b"}]):
            db = u.database("b", "u", "m", "c")
        self.assertEqual("review_required", db["state"])
        self.assertFalse(db["semantic_changes"])
        self.assertEqual(db["fingerprint"], u.hashlib.sha256(b"exceptions\tb\n").hexdigest())

    def test_reverted_intermediate_change(self):
        info = {"old": "v1.2.0", "B": "a", "sequence": {"v1.2.1": ("x", "b"), "v1.2.2": ("y", "c")}}
        with patch.object(u, "changes", return_value={}), patch.object(u, "db_manifest", side_effect=[["migration"], []]):
            self.assertEqual(["v1.2.1: database review"], u.cumulative(info))
        with patch.object(u, "changes", return_value={}), patch.object(u, "db_manifest", return_value=[]):
            self.assertEqual([], u.cumulative(info))

    def test_rebind_exact_only(self):
        row = "x\told\ta\tb\tc\td"
        manifest = ["M\tx\ta\tb\tgo-sql\toriginal\tc\td"]
        self.assertIn("x\tnew\ta\tb\tc\td", u.rebind(row, "old", "new", manifest))
        for source in ["", row + "\n" + row, row.replace("old", "stale"), row.replace("\tc\t", "\tz\t")]:
            with self.assertRaises(ValueError):
                u.rebind(source, "old", "new", manifest)

    def test_shadow_companions(self):
        result = u.shadowed(["a.go", "a_test.go", "aa.go", "a_test/b.go", "old.go"],
                            "a.go|old.go\tx|y")
        self.assertEqual({"a.go": ["x", "y"], "a_test.go": ["x", "y"], "old.go": ["x", "y"]}, result)

    def test_no_automatic_delta_classification(self):
        with self.assertRaisesRegex(ValueError, "unclassified"):
            u.render_ledger("header", {}, {}, {"unknown": "A"}, "report")

    def test_bridge_change_with_identical_counts(self):
        code = "func f() {\n  a()\n}\n"
        patch_text = "@@ -1,3 +1,3 @@\n func f() {\n-  a()\n+  b()\n }\n"
        current = signature(patch_text, code, code.replace("a()", "b()"))
        for different in [patch_text.replace("b()", "c()"), patch_text.replace("f()", "g()"),
                          patch_text.replace("  b()", " if b()")]:
            self.assertNotEqual(current, signature(different, code, code.replace("a()", "b()")))
