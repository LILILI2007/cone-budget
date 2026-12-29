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
