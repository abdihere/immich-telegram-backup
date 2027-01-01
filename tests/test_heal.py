"""Exercise the heal CLI with temporary libraries, Telegram messages and a local Immich API."""
import base64
import contextlib
import hashlib
import io
import os
import shutil
from unittest import mock

from immich_telegram_backup import BackupError, config, heal
from immich_telegram_backup.__main__ import main
from immich_telegram_backup.backup import locked

from .test_core import CoreBase


class HealTest(CoreBase):
    photo = "upload/u1/a.jpg"
    other = "library/admin/2025/b.heic"

    def setUp(self):
        super().setUp()
        for name in ("library", "profile"):
            self.write(f"{name}/.immich", b"")
        self.config.library_writable = True
        self.original = (self.lib / self.photo).read_bytes()
        self.backup()

    def asset(self, rel, data, **fields):
        asset = {"originalPath": self.config.media_location + "/" + rel, "isTrashed": False,
                 "libraryId": None, "checksum": base64.b64encode(hashlib.sha1(data).digest()).decode()}
        asset.update(fields)
        self.fake_immich.assets.append(asset)
        return asset

    def command(self, *args, code=0, connect=False):
        output = io.StringIO()
        with mock.patch.object(config, "load", return_value=self.config), \
                mock.patch("logging.basicConfig"), \
                mock.patch("immich_telegram_backup.__main__.Telegram") as telegram, \
                contextlib.redirect_stdout(output):
            telegram.return_value.__aenter__.return_value = self.tg
            self.assertEqual(main(["heal", *args]), code, output.getvalue())
            self.assertEqual(telegram.call_count, int(connect))
        return output.getvalue()

    def quarantines(self):
        return list(self.lib.glob(".immich-quarantine-*"))

    def test_preview_and_apply_then_stale_reports(self):
        self.asset(self.photo, self.original)
        self.asset(self.other, b"heic data")
        (self.lib / self.photo).unlink()
        self.write(self.other, b"damaged")
        self.fake_immich.reports = {"missing_file": ["/data/" + self.photo],
                                    "checksum_mismatch": ["/data/" + self.other]}
        before = self.tree(self.lib)
        self.config.library_writable = False
        out = self.command()
        self.assertIn("2 to repair", out)
        self.assertIn("Quarantine", out)
        self.command("--yes", code=1)
        self.assertEqual(self.tree(self.lib), before)
        self.assertEqual(self.quarantines(), [])
        self.config.library_writable = True
        before_messages = self.tg.last
        self.assertIn("Repaired 2 of 2", self.command("--yes", connect=True))
        self.assertEqual((self.lib / self.photo).read_bytes(), self.original)
        self.assertEqual((self.lib / self.other).read_bytes(), b"heic data")
        [quarantine] = self.quarantines()
        self.assertEqual((quarantine / self.other).read_bytes(), b"damaged")
        self.assertIn("0 to repair", self.command("--yes"))
        self.assertEqual(self.quarantines(), [quarantine])
        self.assertEqual(self.tg.last, before_messages)
        self.assertEqual(list(self.lib.glob(".heal-*")), [])

    def test_reports_find_an_old_copy_after_a_move_and_index_loss(self):
        (self.lib / self.photo).unlink()
        self.backup()
        shutil.rmtree(self.state)
        self.state.mkdir()
        moved = "library/upload/new/ü.jpg"
        self.config.media_location = "upload"
        self.asset(moved, self.original)
        self.fake_immich.reports["missing_file"] = ["upload/thumbs/ignore", "upload/" + moved]
        self.command("--reports-only", "--yes", connect=True)
        self.assertEqual((self.lib / moved).read_bytes(), self.original)
        self.assertFalse((self.lib / self.photo).exists())
        self.assertFalse((self.state / "index.db").exists())
        self.assertEqual(self.quarantines(), [])

    def test_manifest_detects_silent_damage_but_respects_legitimate_changes(self):
        self.asset(self.photo, self.original)
        path = self.lib / self.photo
        st = path.stat()
        path.write_bytes(b"x" * st.st_size)
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.write(self.other, b"edited")
        self.asset(self.other, b"edited")
        (self.lib / "profile/u1/me.jpg").unlink()
        self.assertIn("0 to repair", self.command("--reports-only"))
        self.assertIn("0 to repair", self.command("--path", "library/"))
        out = self.command("--yes", connect=True)
        self.assertIn("1 to repair", out)
        self.assertIn("profile/u1/me.jpg", out)
        self.assertEqual(path.read_bytes(), self.original)
        self.assertEqual((self.lib / self.other).read_bytes(), b"edited")
        self.assertFalse((self.lib / "profile/u1/me.jpg").exists())

    def test_untracked_external_trashed_and_ambiguous_files_are_never_touched(self):
        paths = [f"upload/u1/{i}.jpg" for i in range(4)]
        self.fake_immich.reports["untracked_file"] = ["/data/" + paths[0]]
        self.fake_immich.reports["checksum_mismatch"] = ["/data/" + p for p in paths]
        for path in paths:
            self.write(path, b"leave this")
        self.asset(paths[0], self.original)
        self.asset(paths[1], self.original, libraryId="external")
        self.asset(paths[2], self.original, isTrashed=True)
        self.asset(paths[3], self.original)
        self.asset(paths[3], self.original)
        before = self.tree(self.lib)
        self.assertIn("4 skipped", self.command("--yes"))
        self.assertEqual(self.tree(self.lib), before)

    def test_no_fallback_to_same_path_when_expected_content_is_missing(self):
        self.asset(self.photo, b"never backed up")
        (self.lib / self.photo).unlink()
        self.assertIn("no unique complete backup", self.command("--yes", code=2))
        self.assertFalse((self.lib / self.photo).exists())

    def test_bad_message_leaves_the_original_in_place(self):
        self.asset(self.photo, self.original)
        path = self.write(self.photo, b"damaged")
        msg, = self.db().execute("""SELECT msg_id FROM parts JOIN contents ON contents.id = parts.content
            WHERE contents.size = ?""", (len(self.original),)).fetchone()
        (self.tg.root / str(msg)).write_bytes(b"bad download")
        self.assertIn("Repaired 0 of 1", self.command("--yes", code=2, connect=True))
        self.assertEqual(path.read_bytes(), b"damaged")
        self.assertEqual(self.quarantines(), [])

    def test_download_must_match_immich_even_if_the_index_is_wrong(self):
        expected = b"something different"
        self.asset(self.photo, expected)
        db = self.db()
        with db:
            db.execute("UPDATE contents SET sha1 = ? WHERE size = ?",
                       (hashlib.sha1(expected).hexdigest(), len(self.original)))
        path = self.write(self.photo, b"keep me")
        self.command("--yes", code=2, connect=True)
        self.assertEqual(path.read_bytes(), b"keep me")
        self.assertEqual(self.quarantines(), [])

    def test_local_and_database_changes_during_download(self):
        asset = self.asset(self.photo, self.original)
        path = self.lib / self.photo
        path.unlink()
        download = self.tg.download

        async def changed(msg, dest):
            await download(msg, dest)
            if path.exists():
                asset["isTrashed"] = True
            else:
                path.write_bytes(b"new arrival")
        self.tg.download = changed
        for _ in range(2):
            self.command("--yes", code=2, connect=True)
            self.assertEqual(path.read_bytes(), b"new arrival")
        self.assertEqual(self.quarantines(), [])

    def test_unsafe_paths_and_missing_mount(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (self.lib / "upload/link").symlink_to(outside)
        (self.lib / "upload/file").symlink_to(outside / "missing")
        paths = ["upload/link/x", "upload/file", "upload/../../outside/x", "upload/.immich",
                 "upload//x", "backups/db", "thumbs/x", "upload/./x", "upload/new.tmp"]
        for path in paths:
            self.asset(path, self.original)
        self.fake_immich.reports["missing_file"] = ["/data/" + path for path in paths] + ["/external/upload/x"]
        self.command("--yes", "--reports-only", code=2)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertTrue((self.lib / "upload/file").is_symlink())
        shutil.rmtree(self.lib / "upload")
        self.asset(self.photo, self.original)
        self.assertIn("check the mount", self.command("--yes", code=2))
        self.assertFalse((self.lib / "upload").exists())
        (self.lib / "upload").mkdir()
        self.assertIn("marker is missing", self.command("--yes", code=2))
        self.assertEqual(list((self.lib / "upload").iterdir()), [])

    def test_busy_or_invalid_metadata(self):
        with locked(self.state):
            self.command("--yes", code=1)
        self.asset(self.photo, self.original, checksum="broken")
        (self.lib / self.photo).unlink()
        self.command("--yes", code=1)
        self.assertFalse((self.lib / self.photo).exists())

    def test_placement_failure_keeps_old_bytes(self):
        path = self.lib / self.photo
        version, _, _ = heal.inspect_file(self.lib, self.photo)
        item = heal.Repair(self.photo, 1, "", version)
        quarantine = self.lib / "saved"
        staged = self.tmp / "download"
        staged.write_bytes(b"new")
        link = os.link

        def fail_placement(src, dest, **kwargs):
            if src == staged and "dst_dir_fd" in kwargs:
                raise PermissionError("placement failed")
            link(src, dest, **kwargs)

        with mock.patch.object(os, "link", side_effect=fail_placement), self.assertRaises(PermissionError):
            heal.place(self.lib, item, staged, quarantine)
        self.assertEqual(path.read_bytes(), self.original)
        self.assertEqual((quarantine / self.photo).read_bytes(), self.original)

    def test_invalid_report_cursor(self):
        self.immich.call = mock.AsyncMock(return_value={"items": [], "nextCursor": "never ends"})

        async def read():
            return [item async for item in self.immich.integrity_reports()]

        with self.assertRaisesRegex(BackupError, "cursor"):
            self.run_async(read())
