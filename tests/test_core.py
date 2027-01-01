"""Runs the real snapshot, upload and restore code against a fake channel and fake Immich."""
import asyncio
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from immich_telegram_backup import BackupError, backup, config as configuration, crypto
from immich_telegram_backup.backup import Uploader, make_snapshot, open_state
from immich_telegram_backup.immich import Immich
from immich_telegram_backup.restore import restore

from .fakes import FakeImmich, FakeTelegram

PW = "correct horse"


class CoreBase(unittest.TestCase):
    """A library, a fake channel and a fake Immich; no tests of its own."""
    mode = "encrypted"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.lib, self.state = self.tmp / "library", self.tmp / "state"
        self.state.mkdir()
        self.tg = FakeTelegram(self.tmp / "tg")
        self.fake_immich = FakeImmich(self.lib)
        self.addCleanup(self.fake_immich.close)
        self.immich = Immich(self.fake_immich.url, "secret", poll=0.01)
        self.config = configuration.Config(
            passphrase=PW, immich_url=self.fake_immich.url, immich_api_key="secret",
            mode=self.mode, library=self.lib, state=self.state, dump_timeout=10)
        self.write("upload/u1/a.jpg", os.urandom(300_000))
        self.write("upload/u1/ünï 📷.jpg", os.urandom(5000))
        self.write("upload/u1/clip.mp4", os.urandom(7 * 2**20 + 3))
        self.write("upload/u1/empty", b"")
        self.write("upload/.immich", b"")
        self.write("library/admin/2025/b.heic", b"heic data")
        self.write("profile/u1/me.jpg", b"face")
        self.write("thumbs/t.webp", b"not backed up")
        self.write("encoded-video/e.mp4", b"not backed up")

    def write(self, rel, data):
        p = self.lib / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p

    def run_async(self, coro):
        return asyncio.run(coro)

    async def _backup(self, upload=True):
        db, key, mode = await open_state(self.config, self.tg)
        try:
            snap = await make_snapshot(self.config, db, self.immich)
            results = await Uploader(self.config, db, key, mode, self.tg).run() if upload else []
        finally:
            db.close()
        return snap, [w for r in results for w in r["warnings"]]

    def backup(self, upload=True):
        return self.run_async(self._backup(upload))

    def upload(self):
        async def go():
            db, key, mode = await open_state(self.config, self.tg)
            try:
                results = await Uploader(self.config, db, key, mode, self.tg).run()
            finally:
                db.close()
            return [w for r in results for w in r["warnings"]]
        return self.run_async(go())

    def restore(self, name="out", **kw):
        out = self.tmp / name
        return out, self.run_async(restore(self.config, self.tg, out, **kw))

    def tree(self, root, dirs=("library", "upload", "profile")):
        # restore adds the .immich marker files Immich checks for
        return {str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mtime_ns)
                for d in dirs for p in (root / d).rglob("*") if p.is_file() and p.name != ".immich"}

    def assert_restores(self, name="out"):
        out, problems = self.restore(name)
        self.assertEqual(problems, [])
        self.assertEqual(self.tree(out), self.tree(self.lib))
        return out

    def db(self):
        db = sqlite3.connect(self.state / "index.db")
        self.addCleanup(db.close)
        return db


class CoreTest(CoreBase):
    def test_roundtrip_with_dump_and_markers(self):
        snap, warnings = self.backup()
        self.assertEqual(warnings, [])
        out = self.assert_restores()
        dumps = list((out / "backups").glob("*.sql.gz"))
        self.assertEqual(len(dumps), 1)
        self.assertEqual(dumps[0].read_bytes(), (self.lib / "backups" / dumps[0].name).read_bytes())
        for d in ("thumbs", "encoded-video", "upload", "library", "profile", "backups"):
            self.assertTrue((out / d / ".immich").exists(), d)
        self.assertFalse((out / "thumbs/t.webp").exists())
        self.assertIsNotNone(self.tg.pin_id)

    def test_one_message_per_distinct_file(self):
        shutil.copy(self.lib / "upload/u1/a.jpg", self.lib / "upload/u1/copy.jpg")
        self.backup()
        db = self.db()
        files = db.execute("SELECT count(*) FROM entries").fetchone()[0]
        contents = db.execute("SELECT count(*) FROM contents").fetchone()[0]
        parts = db.execute("SELECT count(*) FROM parts").fetchone()[0]
        distinct = {p.read_bytes() for d in ("upload", "library", "profile")
                    for p in (self.lib / d).rglob("*") if p.is_file()}
        self.assertEqual(files, 8)
        self.assertEqual(contents, len(distinct) + 1)  # copies stored once; plus the dump
        self.assertEqual(parts, contents)
        self.assertEqual(self.tg.last, parts + 1)  # plus the index
        self.assert_restores()

    def test_second_snapshot_uploads_only_new_content(self):
        self.backup()
        before = self.tg.last
        self.write("upload/u1/new.jpg", b"new photo")
        snap, _ = self.backup()
        self.assertEqual(snap, 2)
        self.assertEqual(self.tg.last, before + 3)  # dump, new.jpg, index
        self.assert_restores()

    def test_unchanged_files_are_not_hashed_again(self):
        self.backup()
        with mock.patch.object(backup, "hash_file", side_effect=backup.hash_file) as h:
            self.backup()
        self.assertEqual(h.call_count, 1)  # only the new dump

    def test_deleted_file_restorable_from_older_snapshot(self):
        self.backup()
        (self.lib / "upload/u1/a.jpg").unlink()
        self.backup()
        out = self.assert_restores()
        self.assertFalse((out / "upload/u1/a.jpg").exists())
        old, problems = self.restore("old", snapshot=1, prefix="upload/u1/a")
        self.assertEqual(problems, [])
        self.assertTrue((old / "upload/u1/a.jpg").exists())

    def test_interrupted_upload_resumes_without_reuploading(self):
        self.tg.fail_after = 3  # dump and two files, then the network goes
        with self.assertRaises(BackupError):
            self.backup()
        self.tg.fail_after, sent_before = None, self.tg.sent
        self.assertEqual(self.upload(), [])
        uploaded = self.db().execute("SELECT count(*) FROM parts").fetchone()[0]
        self.assertEqual(self.tg.last, uploaded + 1)  # nothing sent twice; plus the index
        self.assertGreater(self.tg.sent, sent_before)
        self.assert_restores()

    def test_large_file_split_into_parts_and_resumed(self):
        with mock.patch.object(backup, "PART_SIZE", 2 * 2**20):
            # dump, a.jpg, then clip.mp4 (4 parts): fail after its second part
            self.tg.fail_after = 4
            with self.assertRaises(BackupError):
                self.backup()
            self.tg.fail_after = None
            self.upload()
        parts = self.db().execute(
            "SELECT count(*) FROM parts p JOIN contents c ON c.id = p.content WHERE c.size > 7000000").fetchone()[0]
        self.assertEqual(parts, 4)
        self.assertEqual(self.tg.last, self.db().execute("SELECT count(*) FROM parts").fetchone()[0] + 1)
        self.assert_restores()

    def test_new_snapshot_replaces_unfinished_one(self):
        self.tg.fail_after = 1
        with self.assertRaises(BackupError):
            self.backup()
        self.tg.fail_after = None
        self.write("upload/u1/later.jpg", b"later")
        self.backup()
        statuses = self.db().execute("SELECT id, status FROM snapshots").fetchall()
        self.assertEqual(statuses, [(2, "complete")])
        self.assertEqual(list((self.state / "dumps").iterdir()), [])
        self.assert_restores()

    def test_snapshot_without_upload_survives_immich_pruning_its_dump(self):
        self.backup(upload=False)
        for p in (self.lib / "backups").iterdir():
            p.unlink()
        self.assertEqual(self.upload(), [])
        out = self.assert_restores()
        self.assertEqual(len(list((out / "backups").glob("*.sql.gz"))), 1)

    def test_file_deleted_before_upload_is_a_warning(self):
        self.backup(upload=False)
        (self.lib / "upload/u1/a.jpg").unlink()
        warnings = self.upload()
        self.assertEqual(len(warnings), 1)
        self.assertIn("a.jpg", warnings[0])
        self.assert_restores()

    def test_lost_state_is_recovered_from_pin(self):
        self.backup()
        shutil.rmtree(self.state)
        self.state.mkdir()
        before = self.tg.last
        self.write("upload/new.jpg", b"new")
        self.backup()
        self.assertEqual(self.tg.last, before + 3)  # dump, new.jpg, index: nothing re-uploaded
        self.assert_restores()

    def test_restore_on_new_machine_uses_pinned_index(self):
        self.backup()
        shutil.rmtree(self.state)
        self.state.mkdir()
        self.assert_restores()
        self.assertFalse((self.state / "index.db").exists())  # restore leaves no state behind

    def test_restore_resumes_and_never_overwrites(self):
        self.backup()
        out = self.tmp / "out"
        (out / "upload/u1").mkdir(parents=True)
        (out / "upload/u1/a.jpg").write_bytes(b"mine")
        _, problems = self.restore()
        self.assertEqual(len(problems), 1)
        self.assertEqual((out / "upload/u1/a.jpg").read_bytes(), b"mine")
        sent = len(list(self.tg.root.iterdir()))
        _, problems = self.restore()  # everything else is already there
        self.assertEqual(len(problems), 1)
        self.assertEqual(len(list(self.tg.root.iterdir())), sent)

    def test_damaged_message_is_reported(self):
        self.backup()
        db = self.db()
        msg = db.execute("""SELECT p.msg_id FROM parts p JOIN contents c ON c.id = p.content
                            WHERE c.size = 5000""").fetchone()[0]
        path = self.tg.root / str(msg)
        data = bytearray(path.read_bytes())
        data[-20] ^= 1
        path.write_bytes(bytes(data))
        _, problems = self.restore()
        self.assertEqual(len(problems), 1)
        self.assertIn("ünï", problems[0])

    def test_wrong_passphrase(self):
        self.backup()
        self.config.passphrase = "wrong"
        with self.assertRaises(BackupError):
            self.run_async(open_state(self.config, self.tg))
        shutil.rmtree(self.state)
        self.state.mkdir()
        with self.assertRaises(BackupError):
            self.restore()

    def test_mode_cannot_change(self):
        self.backup()
        self.config.mode = "plain" if self.mode == "encrypted" else "encrypted"
        with self.assertRaises(BackupError):
            self.run_async(open_state(self.config, self.tg))
        self.config.mode = ""  # unset: use the index's mode
        self.run_async(open_state(self.config, self.tg))[0].close()

    def test_unmounted_library_aborts_before_dump(self):
        shutil.rmtree(self.lib)
        self.write("upload/.immich", b"")
        with self.assertRaises(BackupError):
            self.backup()
        self.assertEqual(self.fake_immich.dump_count, 0)

    def test_immich_errors(self):
        self.config.immich_api_key = ""
        self.immich = Immich(self.fake_immich.url, "wrong", poll=0.01)
        with self.assertRaisesRegex(BackupError, "API key"):
            self.backup()
        self.immich = Immich(self.fake_immich.url, "secret", poll=0.01)
        self.fake_immich.fail_dumps = True
        with self.assertRaisesRegex(BackupError, "dump failed"):
            self.backup()
        self.immich = Immich("http://127.0.0.1:9", "secret", poll=0.01)
        with self.assertRaisesRegex(BackupError, "not reachable"):
            self.backup()

    def test_no_plaintext_in_channel_for_dump_and_index(self):
        self.backup()
        self.assertNotIn(b"dump 1 ", self.tg.contents())


class ParallelTest(CoreTest):
    """Every core test again, with three upload workers."""

    async def _backup(self, upload=True):
        db, key, mode = await open_state(self.config, self.tg)
        try:
            snap = await make_snapshot(self.config, db, self.immich)
            results = (await Uploader(self.config, db, key, mode, self.tg, extra=[self.tg, self.tg]).run()
                       if upload else [])
        finally:
            db.close()
        return snap, [w for r in results for w in r["warnings"]]

    def upload(self):
        async def go():
            db, key, mode = await open_state(self.config, self.tg)
            try:
                results = await Uploader(self.config, db, key, mode, self.tg, extra=[self.tg, self.tg]).run()
            finally:
                db.close()
            return [w for r in results for w in r["warnings"]]
        return self.run_async(go())

    def test_identical_files_uploaded_once_by_parallel_workers(self):
        data = os.urandom(50_000)
        for i in range(9):
            self.write(f"upload/u2/same{i}.jpg", data)
        self.backup()
        db = self.db()
        self.assertEqual(db.execute("SELECT count(*) FROM contents WHERE size = 50000").fetchone()[0], 1)
        self.assertEqual(db.execute("SELECT count(*) FROM parts p JOIN contents c ON c.id = p.content "
                                    "WHERE c.size = 50000").fetchone()[0], 1)
        self.assert_restores()

    def test_speed_limit(self):
        self.config.upload_limit = 4 * 1024  # 4 MiB/s; the library is about 7.3 MiB
        started = time.monotonic()
        self.backup()
        self.assertGreater(time.monotonic() - started, 1.0)


class PlainModeTest(CoreTest):
    mode = "plain"

    def test_files_readable_in_channel(self):
        self.backup()
        by_name = {name: (self.tg.root / str(i)).read_bytes() for i, (name, _) in self.tg.names.items()}
        self.assertEqual(by_name["b.heic"], b"heic data")
        captions = {c for _, c in self.tg.names.values()}
        self.assertIn("library/admin/2025/b.heic", captions)


class EncryptedModeTest(unittest.TestCase):
    def test_files_not_readable_in_channel(self):
        t = CoreTest("test_roundtrip_with_dump_and_markers")
        t.setUp()
        try:
            t.backup()
            self.assertNotIn(b"heic data", t.tg.contents())
            self.assertNotIn(b"b.heic", repr(t.tg.names).encode())
        finally:
            t.doCleanups()


class CryptoTest(unittest.TestCase):
    def setUp(self):
        self.key = crypto.Key(PW, b"s" * 16)

    def roundtrip(self, data):
        import io
        enc = io.BytesIO()
        crypto.encrypt_stream(self.key, io.BytesIO(data), enc, len(data))
        self.assertEqual(len(enc.getvalue()), crypto.encrypted_size(len(data)))
        out = io.BytesIO()
        crypto.decrypt_stream(self.key, io.BytesIO(enc.getvalue()), out)
        self.assertEqual(out.getvalue(), data)
        return enc.getvalue()

    def test_sizes(self):
        for n in (0, 1, crypto.SEGMENT - 1, crypto.SEGMENT, crypto.SEGMENT + 1, 3 * crypto.SEGMENT):
            self.roundtrip(os.urandom(n))

    def test_truncation_detected(self):
        import io
        enc = self.roundtrip(os.urandom(2 * crypto.SEGMENT))
        head = len(crypto.MAGIC) + 16
        for length in (head, head + 3, head + crypto.SEGMENT + crypto.OVERHEAD):
            with self.assertRaises(BackupError):
                crypto.decrypt_stream(self.key, io.BytesIO(enc[:length]), io.BytesIO())


class ConfigTest(unittest.TestCase):
    def test_proxy(self):
        self.assertIsNone(configuration.parse_proxy(""))
        self.assertEqual(configuration.parse_proxy("socks5h://127.0.0.1:10808"), {
            "proxy_type": "socks5", "addr": "127.0.0.1", "port": 10808, "rdns": True})
        p = configuration.parse_proxy("http://us%40r:p%3Ass@proxy.lan:8080")
        self.assertEqual((p["proxy_type"], p["username"], p["password"]), ("http", "us@r", "p:ss"))
        for bad in ("127.0.0.1:10808", "socks5h://127.0.0.1", "ftp://h:1", "socks5://h:x"):
            with self.assertRaises(BackupError):
                configuration.parse_proxy(bad)

    def test_load(self):
        c = configuration.load({"TG_API_ID": "12", "BACKUP_DIRS": "upload, /library/", "BACKUP_MODE": "Plain"})
        self.assertEqual((c.api_id, c.dirs, c.mode), (12, ["upload", "library"], "plain"))
        self.assertFalse(c.library_writable)
        c = configuration.load({"LIBRARY_WRITABLE": "true", "IMMICH_MEDIA_LOCATION": "/custom/"})
        self.assertTrue(c.library_writable)
        self.assertEqual(c.media_location, "/custom")
        with self.assertRaises(BackupError):
            configuration.load({"BACKUP_MODE": "zip"})
        with self.assertRaises(BackupError):
            configuration.load({"TG_API_ID": "abc"})
