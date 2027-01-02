import importlib.util
from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("encrypted_backup", Path(__file__).parents[1] / "scripts" / "encrypted_backup.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

URL = "postgresql://backup:p%40ss@private:5432/aura?sslmode=require"

class BackupTests(unittest.TestCase):
    def fake_bin(self, tmp_path, dump_status=0, age_status=0):
        binpath = tmp_path / "bin"
        binpath.mkdir()
        for name, body in {
            "pg_dump": f'#!/bin/sh\nprintf "synthetic-data"\nexit {dump_status}\n',
            "age": f'#!/bin/sh\n/bin/cat >/dev/null\nprintf "synthetic-encrypted"\nexit {age_status}\n',
        }.items():
            p = binpath / name
            p.write_text(body)
            p.chmod(0o700)
        return patch.dict(os.environ, {"PATH": str(binpath) + os.pathsep + os.environ.get("PATH", "")})

    def test_pg_config(self):
        d = mod.pg_env(URL)
        self.assertEqual(d["PGPASSWORD"], "p@ss")
        self.assertEqual(d["PGSSLMODE"], "require")
        self.assertEqual(d["PGDATABASE"], "aura")

    def test_fail_closed_url(self):
        for url in ("postgres://x:y@h/db?sslmode=disable", "http://x:y@h/db", "postgres://x:y@h/db?secret=x"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                mod.pg_env(url)

    def test_success_publishes_encrypted_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.fake_bin(root):
                path = mod.backup(URL, "age1fake", root / "out")
            self.assertEqual(path.read_bytes(), b"synthetic-encrypted")
            self.assertEqual(path.stat().st_mode & 0o077, 0)
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_failed_pipeline_leaves_no_file(self):
        for dump, age in [(1,0),(0,1)]:
            with self.subTest(dump=dump,age=age), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                with self.fake_bin(root, dump, age):
                    folder = root / "out"
                    with self.assertRaises(RuntimeError):
                        mod.backup(URL, "age1fake", folder)
                self.assertEqual(list(folder.iterdir()), [])

if __name__ == "__main__":
    unittest.main()
