import hashlib
import importlib.util
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "package_r2", Path(__file__).resolve().parents[1] / "src/nougen_shards/package_r2.py")
pkg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pkg)


class PackagePublicationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.old = self.root / "example"
        self.old.mkdir()
        (self.old / "old.txt").write_text("old fixture", encoding="utf-8")
        fh = io.BytesIO()
        with tarfile.open(fileobj=fh, mode="w:gz") as tf:
            folder = tarfile.TarInfo("example")
            folder.type = tarfile.DIRTYPE
            tf.addfile(folder)
            entry = tarfile.TarInfo("example/new.txt")
            entry.size = 3
            tf.addfile(entry, io.BytesIO(b"new"))
        data = fh.getvalue()
        manifest = json.dumps({"schema": pkg.SCHEMA, "repos": {"example": {
            "folder": "example", "url": "fixture-archive",
            "sha256": hashlib.sha256(data).hexdigest(), "commit": "abc123",
            "committed": "synthetic"}}}).encode()
        mock = patch.object(pkg, "_fetch", side_effect=lambda url, *a: data if url == "fixture-archive" else manifest)
        mock.start()
        self.addCleanup(mock.stop)

    def publish(self):
        return pkg.install_from("fixture-manifest", str(self.root), force=True)

    def test_successful_reinstall_replaces_old_tree(self):
        self.assertEqual(self.publish()["repos"]["example"]["state"], "installed")
        self.assertFalse((self.old / "old.txt").exists())
        self.assertTrue((self.old / ".nougen-dist.json").exists())
        self.assertEqual((self.old / "new.txt").read_bytes(), b"new")

    def test_failed_publish_restores_old_tree(self):
        replace = Path.replace

        def fail_staged(source, dest):
            if source.parent.name.startswith(".nougen-stage-"):
                raise OSError("fixture publication failure")
            return replace(source, dest)

        with patch.object(Path, "replace", fail_staged), self.assertRaisesRegex(OSError, "fixture"):
            self.publish()
        self.assertEqual((self.old / "old.txt").read_text(encoding="utf-8"), "old fixture")
        self.assertEqual(list(self.root.glob(".nougen-recovery-*")), [])

    def test_failed_rollback_retains_recovery_tree(self):
        replace = Path.replace

        def fail_destination(source, dest):
            if dest == self.old:
                raise OSError("fixture rename failure")
            return replace(source, dest)

        with patch.object(Path, "replace", fail_destination), self.assertRaisesRegex(pkg.R2Error, "previous install retained"):
            self.publish()
        backups = list(self.root.glob(".nougen-recovery-*/previous/old.txt"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding="utf-8"), "old fixture")


if __name__ == "__main__":
    unittest.main()
