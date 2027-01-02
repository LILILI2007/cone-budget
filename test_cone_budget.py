import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cone_budget as cb


class Budget(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.repo = Path(tmp.name) / "example"
        cls.repo.mkdir()
        cls.git("init", "-q", "--template=")
        cls.git("config", "core.autocrlf", "false")
        for name, size in {"b": 8, "a": 8, "p/f": 5, "p/q/g": 4,
                           "p/q/deep/h": 1, "p/s/i": 2, "x y/文/z": 3}.items():
            path = cls.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x" * size)
        cls.git("add", "-f", ".")
        cls.commit()
        head = cls.git("rev-parse", "HEAD").strip().decode()
        cls.git("update-index", "--add", "--cacheinfo", f"160000,{head},p/q/mod")
        oid = cls.git("hash-object", "-w", "--stdin", data=b"g").strip().decode()
        cls.git("update-index", "--add", "--cacheinfo", f"120000,{oid},p/q/link")
        cls.commit()

    @classmethod
    def git(cls, *args, data=None):
        return subprocess.run(["git", "-C", cls.repo, *args], input=data,
                              capture_output=True, check=True).stdout

    @classmethod
    def commit(cls):
        cls.git("-c", "user.name=test", "-c", "user.email=t@example.invalid",
                "commit", "--no-gpg-sign", "-qm", "fixture")

    def run_cli(self, *args):
        return subprocess.run([sys.executable, cb.__file__, "-C", self.repo, *args],
                              capture_output=True)

    def row(self, *dirs, **kwargs):
        return cb.estimate(self.repo, "HEAD~", dirs, **kwargs)

    def test_counts(self):
        r = self.row("p/q")
        self.assertEqual([r[k] for k in ("full_bytes", "selected_bytes", "omitted_bytes",
                                         "requested_bytes", "implicit_bytes", "selected_blobs")],
                         [31, 26, 5, 5, 21, 5])

    def test_order(self):
        r = self.row("p/q", largest=2)
        self.assertEqual([p["path"] for p in r["largest_implicit"]], ["a", "b"])
        self.assertEqual(r["implicit_count"], 3)

    def test_overlap(self):
        self.assertEqual(self.row("p", "p/q/", "p")["requested_bytes"], 12)

    def test_multiple(self):
        self.assertEqual(self.row("p/s", "x y/文")["selected_bytes"], 26)

    def test_subdir(self):
        self.assertEqual(cb.estimate(self.repo / "p", "HEAD~", ["p/q"]), self.row("p/q"))

    def test_bare(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.git("clone", "--bare", "-q", "--no-local", ".", tmp)
            self.assertEqual(cb.estimate(tmp, "HEAD~", ["p/q"]), self.row("p/q"))

    def test_gitlink_and_symlink(self):
        r = cb.estimate(self.repo, "HEAD", ["p/q"])
        self.assertEqual(r["gitlinks"], ["p/q/mod"])
        self.assertEqual(r["requested_bytes"], 6)

    def test_real_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.git("clone", "-q", "--no-checkout", ".", tmp)
            self.git("-C", tmp, "checkout", "-q", "--detach", "HEAD~")
            self.git("-C", tmp, "sparse-checkout", "set", "--cone", "p/q")
            paths = ["a", "b", "p/f", "p/q/g", "p/q/deep/h", "p/s/i", "x y/文/z"]
            actual = sum((Path(tmp) / p).stat().st_size for p in paths if (Path(tmp) / p).exists())
            (Path(tmp) / "a").write_bytes(b"dirty")
            index = Path(tmp) / ".git/index"
            before = index.read_bytes()
            self.assertEqual(cb.estimate(tmp, "HEAD", ["p/q"])["selected_bytes"], actual)
            self.assertEqual(index.read_bytes(), before)
            self.assertEqual((Path(tmp) / "a").read_bytes(), b"dirty")

    def test_exact(self):
        r = self.run_cli("p/q", "--limit", "27")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(b"27 met", r.stdout)

    def test_over(self):
        r = self.run_cli("p/q", "--limit", "26", "--json", "--largest", "0")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(json.loads(r.stdout)["largest_implicit"], [])

    def test_missing_and_files(self):
        for path in ("missing", "a", "p/q/mod"):
            self.assertEqual(self.run_cli(path).returncode, 2)

    def test_invalid(self):
        for path in ("", "/", ".", "../p", "p//q", "#p", "!p", "p?", "p\nq", "p\\q", " p"):
            with self.assertRaises(ValueError):
                self.row(path)

    def test_limits(self):
        for key in ("limit", "largest"):
            with self.assertRaises(ValueError):
                self.row("p", **{key: -1})

    def test_incomplete(self):
        with patch.object(cb, "git", side_effect=[b"tree", b"100644 blob oid BAD\ta\0"]):
            with self.assertRaises(ValueError):
                self.row("p")

    def test_revision(self):
        self.assertEqual(self.run_cli("--rev=--help", "p").returncode, 2)

    def test_nonrepo(self):
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(ValueError):
            cb.estimate(tmp, "HEAD", ["p"])


class Projection(unittest.TestCase):
    def project(self, entries):
        with patch.object(cb, "git", return_value=json.dumps({"files": entries}).encode()):
            files = {"a": 120, "b": 120, "c": 130, "mod": None}
            r = cb.expand(".", "tree", files, {"a", "b", "mod"})
            return r, files

    def item(self, name, size=200, oid="a"):
        return dict(name=name, size=size, oid_type="sha256", oid=oid * 64)

    def test_repeated_payload(self):
        r, files = self.project([self.item("a"), self.item("b"), self.item("c", 300, "b")])
        self.assertEqual(files["c"], 300)
        self.assertEqual(r["unique_lfs_bytes"], 200)
        self.assertEqual(r["selected_pointer_mode_bytes"], 240)
        self.assertEqual(r["selected_lfs_paths"], 2)

    def test_empty(self):
        for value in (None, []):
            self.assertEqual(self.project(value)[0]["unique_lfs_objects"], 0)

    def test_bad_inventory(self):
        for value in ({}, [None], [{}], [self.item("missing")], [self.item("mod")],
                      [self.item("a", -1)], [self.item("a", True)], [self.item("a", oid="x")]):
            with self.assertRaises(ValueError):
                self.project(value)

    def test_conflict(self):
        for other in (self.item("a"), self.item("b", 400)):
            with self.assertRaises(ValueError):
                self.project([self.item("a"), other])

    def test_bad_response(self):
        for value in (b"{}", b"[]", b"invalid"):
            with patch.object(cb, "git", return_value=value), self.assertRaises(ValueError):
                cb.expand(".", "tree", {}, set())

    def test_limit_and_order(self):
        data = json.dumps({"files": [self.item("a")]}).encode()
        with patch.object(cb, "git", return_value=data), \
                patch.object(cb, "inventory", return_value=("tree", {"p"}, {"a": 120, "p/x": 1})), \
                patch.object(cb, "selected_paths", return_value={"a", "p/x"}):
            r = cb.estimate(".", "HEAD", ["p"], limit=150, expand_lfs=True)
            self.assertTrue(r["over_limit"])
            self.assertEqual(r["largest_implicit"], [{"path": "a", "bytes": 200}])


class Growth(unittest.TestCase):
    def plan(self, current, **kwargs):
        with patch.object(cb, "inventory", return_value=(
                "tree", {"p"}, {"a": 8, "b": 8, "p/f": 9, "p/mod": None, "x/y": 100})), \
                patch.object(cb, "selected_paths", return_value={"a", "b", "p/f", "p/mod"}), \
                patch.object(cb, "current_paths", return_value=current):
            return cb.estimate(".", "HEAD", ["p"], add_to_current=True, **kwargs)

    def test_union(self):
        r = self.plan({"a", "b", "x/y"}, max_added=9, limit=120)
        self.assertEqual(r["current_bytes"], 116)
        self.assertEqual(r["added_bytes"], 9)
        self.assertEqual(r["selected_bytes"], 125)
        self.assertEqual(r["added_gitlinks"], ["p/mod"])
        self.assertTrue(r["over_limit"])
        self.assertFalse(r["over_added"])

    def test_no_change(self):
        r = self.plan({"a", "b", "p/f", "p/mod"}, max_added=0)
        self.assertEqual(r["added_bytes"], 0)
        self.assertFalse(r["over_added"])
        self.assertEqual(r["added_gitlinks"], [])

    def test_added_limit(self):
        r = self.plan({"a"}, largest=1, max_added=16)
        self.assertTrue(r["over_added"])
        self.assertFalse(r["over_limit"])
        self.assertEqual(r["added_blobs"], 2)
        self.assertEqual(r["largest_added"], [{"path": "p/f", "bytes": 9}])

    def test_bad_options(self):
        with self.assertRaises(ValueError):
            cb.estimate(".", "HEAD", ["p"], max_added=8)
        with self.assertRaises(ValueError):
            self.plan(set(), max_added=-1)

    def test_noncone(self):
        with patch.object(cb, "git", side_effect=[b"true", b"false"]):
            with self.assertRaises(ValueError):
                cb.current_paths(".", {})

    def test_lfs_growth(self):
        item = dict(name="p/f", size=500, oid_type="sha256", oid="a" * 64)
        with patch.object(cb, "git", return_value=json.dumps({"files": [item]}).encode()):
            r = self.plan({"a", "b"}, expand_lfs=True)
            self.assertEqual(r["added_bytes"], 500)
            self.assertEqual(r["selected_bytes"], 516)


class Outside(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.git("init", "-q", "--template=")
        for name in ["keep/a", "extra/b", "extra/c", "missing/d"]:
            path = self.repo / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"same")
        self.git("add", "-f", ".")
        self.git("-c", "user.name=test", "-c", "user.email=t@example.invalid",
                 "commit", "--no-gpg-sign", "-qm", "fixture")

    def git(self, *args, data=None):
        return subprocess.run(["git", "-C", self.repo, *args], input=data,
                              capture_output=True, check=True).stdout

    def test_sparse_index(self):
        self.git("sparse-checkout", "set", "--cone", "--sparse-index", "keep")
        extra = self.repo / "extra"
        extra.mkdir(exist_ok=True)
        (extra / "b").write_bytes(b"same")
        (extra / "c").write_bytes(b"modified")
        (extra / "other").write_bytes(b"untracked")
        index = self.repo / ".git/index"
        before = index.read_bytes()
        row = cb.outside_current(self.repo / "keep", largest=1, limit=12)
        self.assertEqual(index.read_bytes(), before)
        self.assertEqual(row, dict(outside_count=2, outside_bytes=12,
                                   largest_outside=[dict(path="extra/c", bytes=8)],
                                   limit=12, over_limit=False))

    def test_patterns(self):
        self.git("sparse-checkout", "set", "--no-cone", "/keep/", "/extra/b")
        (self.repo / "extra/c").write_bytes(b"")
        row = cb.outside_current(self.repo, largest=0, limit=0)
        self.assertEqual(row["outside_count"], 1)
        self.assertEqual(row["largest_outside"], [])
        self.assertFalse(row["over_limit"])

    def test_conflict(self):
        self.git("sparse-checkout", "set", "--cone", "keep")
        oid = self.git("rev-parse", "HEAD:keep/a").strip()
        self.git("update-index", "--index-info",
                 data=b"0 " + b"0"*len(oid) + b"\tkeep/a\n100644 " + oid + b" 2\tkeep/a\n")
        with self.assertRaisesRegex(ValueError, "conflicts"):
            cb.outside_current(self.repo)

    def test_invalid(self):
        with self.assertRaisesRegex(ValueError, "active sparse"):
            cb.outside_current(self.repo)
        for path in ["../a", "/a", "keep/a/child"]:
            with self.assertRaises(ValueError):
                cb.disk_size(self.repo, path, {})
        with patch.object(Path, "lstat") as info:
            info.return_value.st_mode = cb.stat.S_IFLNK
            with self.assertRaisesRegex(ValueError, "parent"):
                cb.disk_size(self.repo, "link/file", {})

    def test_untracked(self):
        (self.repo / ".gitignore").write_bytes(b"*\n!*/\n!visible.dat\n")
        self.git("add", "-f", ".gitignore")
        self.git("sparse-checkout", "set", "--cone", "--sparse-index", "keep")
        (self.repo / "keep/local").write_bytes(b"inside")
        (self.repo / "extra").mkdir(exist_ok=True)
        (self.repo / "extra/b").write_bytes(b"tracked")
        (self.repo / "extra/local").write_bytes(b"ignore")
        (self.repo / "extra/visible.dat").write_bytes(b"data")
        row = cb.outside_current(self.repo, largest=1, limit=9, untracked=True)
        self.assertEqual(row, dict(outside_bytes=10, outside_count=2, limit=9,
                                   ignored_count=1, ignored_bytes=6, nonignored_count=1,
                                   nonignored_bytes=4, over_limit=True,
                                   largest_outside=[dict(path="extra/local", bytes=6, ignored=True)]))

    def test_untracked_changed(self):
        with patch.object(cb, "git", return_value=b"same\0"):
            with self.assertRaisesRegex(ValueError, "changed"):
                cb.untracked_files(self.repo)

    def test_untracked_missing(self):
        self.git("sparse-checkout", "set", "--cone", "keep")
        with patch.object(cb, "untracked_files", return_value={"extra/gone": True}):
            with self.assertRaisesRegex(ValueError, "disappeared"):
                cb.outside_current(self.repo, untracked=True)
