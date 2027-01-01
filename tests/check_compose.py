"""Validate deployment variants using only synthetic configuration and no Docker daemon."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class ComposeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for path in ROOT.glob("compose*.yaml"):
            shutil.copy(path, self.root)
        self.settings = self.root / ".env"
        self.settings.write_text(
            "UPLOAD_LOCATION=/srv/photos and videos\nBACKUP_UID=1001\nBACKUP_GID=2345\n"
            "BACKUP_PASSPHRASE=sample$HOME#literal\nWEB_ALLOW_HEAL=true\nLIBRARY_WRITABLE=true\n"
            "BACKUP_IMAGE=ghcr.io/example/backup:v1.2.3\n")

    def render(self, *overlays):
        cmd = ["docker", "compose", "-f", "compose.yaml"]
        for name in overlays:
            cmd += ["-f", f"compose.{name}.yaml"]
        cmd += ["config", "--format", "json"]
        return subprocess.run(cmd, cwd=self.root, text=True, capture_output=True,
                              env={"PATH": os.environ["PATH"], "HOME": str(Path.home())})

    def test_variants(self):
        for overlays in ((), ("image",), ("writable",), ("image", "writable")):
            with self.subTest(overlays=overlays):
                result = self.render(*overlays)
                self.assertEqual(result.returncode, 0, result.stderr)
                service = json.loads(result.stdout)["services"]["backup"]
                self.assertEqual(service["user"], "1001:2345")
                self.assertEqual(service["command"], ["serve"])
                self.assertEqual(service["network_mode"], "host")
                self.assertTrue(service["read_only"])
                self.assertEqual("build" in service, "image" not in overlays)
                if "image" in overlays:
                    self.assertEqual(service["image"], "ghcr.io/example/backup:v1.2.3")
                mounts = {v["target"]: v for v in service["volumes"]}
                self.assertEqual(len(service["volumes"]), 2)
                self.assertEqual(mounts["/library"]["source"], "/srv/photos and videos")
                self.assertEqual(mounts["/state"]["source"], str(Path.home() / ".local/state/immich-telegram-backup"))
                self.assertFalse(mounts["/state"].get("read_only", False))
                for mount in mounts.values():
                    self.assertEqual(mount["type"], "bind")
                    self.assertFalse(mount.get("bind", {}).get("create_host_path", False))
                writable = "writable" in overlays
                self.assertEqual(mounts["/library"].get("read_only", False), not writable)
                env = service["environment"]
                # Some Compose releases escape $ when serializing a reusable config.
                self.assertIn(env["BACKUP_PASSPHRASE"], ("sample$HOME#literal", "sample$$HOME#literal"))
                for flag in ("LIBRARY_WRITABLE", "WEB_ALLOW_HEAL"):
                    self.assertEqual(env[flag], str(writable).lower())

    def test_required_settings(self):
        self.settings.write_text("BACKUP_UID=1001\nBACKUP_GID=2345\n")
        self.assertNotEqual(self.render().returncode, 0)
        self.settings.write_text("UPLOAD_LOCATION=/srv/photos\n")
        self.assertNotEqual(self.render().returncode, 0)
        self.settings.write_text("UPLOAD_LOCATION=/srv/photos\nBACKUP_UID=1001\nBACKUP_GID=2345\n")
        self.assertNotEqual(self.render("image").returncode, 0)


if __name__ == "__main__":
    unittest.main()
