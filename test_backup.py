"""Runs the real backup/restore code against a fake channel: python -m unittest"""
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

import backup

PW = "correct horse"
PACK = 20 * 2**20


class FakeTelegram:
    def __init__(self, root):
        self.root, self.last, self.pin_id, self.fail_after = root, 0, None, None
        self.sent = 0  # bytes uploaded
        root.mkdir()

    def upload(self, path, name, caption=""):
        if self.fail_after is not None:
            if self.fail_after == 0:
                raise OSError("network down")
            self.fail_after -= 1
        self.last += 1
        shutil.copy(path, self.root / str(self.last))
        self.sent += Path(path).stat().st_size
        return self.last

    def download(self, msg_id, path):
        if not (self.root / str(msg_id)).exists():
            raise backup.BackupError("missing")
        shutil.copy(self.root / str(msg_id), path)

    def sizes(self, ids):
        return {i: (self.root / str(i)).stat().st_size for i in ids if (self.root / str(i)).exists()}

    def pinned(self):
        return self.pin_id

    def pin(self, msg_id):
        self.pin_id = msg_id

    def delete(self, msg_id):
        (self.root / str(msg_id)).unlink()


class BackupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.src, self.state = self.tmp / "src", self.tmp / "state"
        self.state.mkdir()
        self.tg = FakeTelegram(self.tmp / "tg")
        self.write("upload/u1/a.jpg", os.urandom(300_000))
        self.write("upload/u1/ünï 📷.jpg", os.urandom(5000))
        self.write("upload/u1/big.mp4", os.urandom(50 * 2**20 + 7))  # spans several packs
        self.write("upload/u1/empty", b"")
        self.write("backups/immich-db-backup-1.sql.gz", b"dump")
        self.write("thumbs/t.webp", b"not backed up")

    def write(self, rel, data):
        p = self.src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p

    def run_backup(self):
        return backup.run_backup(self.tg, self.src, self.state, PW, ["upload", "backups"], PACK)

    def tree(self, root):
        return {str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mtime_ns)
                for p in root.rglob("*") if p.is_file() and "thumbs" not in p.parts}

    def assert_restores(self, name="out"):
        out = self.tmp / name
        self.assertEqual(backup.restore(self.tg, out, PW), [])
        self.assertEqual(self.tree(out), self.tree(self.src))

    def test_roundtrip(self):
        self.assertEqual(self.run_backup(), [])
        self.assert_restores()
        for p in self.tg.root.iterdir():
            self.assertNotIn(b"a.jpg", p.read_bytes())

    def test_unchanged_run_uploads_nothing(self):
        self.run_backup()
        before = self.tg.last
        self.run_backup()
        self.assertEqual(self.tg.last, before)

    def test_move_and_duplicate_only_upload_index(self):
        self.run_backup()
        before = self.tg.last
        (self.src / "upload/u1/big.mp4").rename(self.src / "upload/moved.mp4")
        shutil.copy(self.src / "upload/u1/a.jpg", self.src / "upload/dup.jpg")
        self.run_backup()
        self.assertEqual(self.tg.last, before + 1)
        self.assert_restores()

    def test_deleted_file_restorable_from_old_index(self):
        self.run_backup()
        old = self.tg.pin_id
        (self.src / "upload/u1/a.jpg").unlink()
        self.run_backup()
        self.assert_restores()
        backup.restore(self.tg, self.tmp / "old", PW, "upload/u1/a", old)
        self.assertEqual([p.name for p in (self.tmp / "old").rglob("*.jpg")], ["a.jpg"])

    def test_lost_state_is_recovered(self):
        self.run_backup()
        before = self.tg.last
        shutil.rmtree(self.state)
        self.state.mkdir()
        self.write("upload/new.jpg", b"new")
        self.run_backup()
        self.assertEqual(self.tg.last, before + 2)  # one pack, one index
        self.assert_restores()

    def test_interrupted_at_every_upload(self):
        for n in range(5):
            self.write("upload/extra.jpg", os.urandom(100))
            self.tg.fail_after = n
            try:
                self.run_backup()
            except OSError:
                pass
        self.tg.fail_after = None
        self.run_backup()
        self.assert_restores()

    def test_interrupted_large_file_resumes(self):
        # big.mp4 spans three 20 MiB packs; the third upload fails
        self.tg.fail_after = 2
        with self.assertRaises(OSError):
            self.run_backup()
        self.tg.fail_after, self.tg.sent = None, 0
        self.run_backup()
        # Two packs held 4 of its 7 chunks: resend the other 3 (~18 MiB), not all 50 MiB
        self.assertLess(self.tg.sent, 20 * 2**20)
        self.assert_restores()

    def test_repeated_chunks_stored_once(self):
        chunk = os.urandom(backup.CHUNK)
        self.write("upload/u1/repeats.bin", chunk * 3)
        self.write("upload/u1/prefix.bin", chunk + b"tail")
        self.tg.sent = 0
        self.run_backup()
        self.assertLess(self.tg.sent, 50 * 2**20 + 2 * backup.CHUNK)  # big.mp4 + one copy + slack
        self.assert_restores()

    def test_failed_index_publish_is_retried(self):
        self.run_backup()
        self.write("upload/new.jpg", b"new")
        self.tg.fail_after = 1  # the pack succeeds, the index does not
        with self.assertRaises(OSError):
            self.run_backup()
        self.tg.fail_after = None
        self.run_backup()
        self.assert_restores()

    def test_wrong_passphrase(self):
        self.run_backup()
        with self.assertRaises(backup.BackupError):
            backup.restore(self.tg, self.tmp / "out", "wrong")
        with self.assertRaises(backup.BackupError):
            backup.open_state(self.tg, self.state, "wrong")

    def test_unmounted_source_aborts(self):
        self.run_backup()
        shutil.rmtree(self.src)
        self.write("upload/.immich", b"")
        with self.assertRaises(backup.BackupError):
            self.run_backup()

    def test_missing_dump_warns(self):
        (self.src / "backups/immich-db-backup-1.sql.gz").unlink()
        self.assertIn("No Immich database dump", self.run_backup()[0])

    def test_dump_older_than_files_warns(self):
        os.utime(self.src / "backups/immich-db-backup-1.sql.gz", (1e9, 1e9))
        self.assertIn("after the newest database dump", self.run_backup()[0])

    def test_restore_never_overwrites(self):
        self.run_backup()
        out = self.tmp / "out"
        (out / "upload/u1").mkdir(parents=True)
        (out / "upload/u1/a.jpg").write_bytes(b"mine")
        self.assertEqual(len(backup.restore(self.tg, out, PW)), 1)
        self.assertEqual((out / "upload/u1/a.jpg").read_bytes(), b"mine")

    def test_verify_and_repair_lost_pack(self):
        self.run_backup()
        self.assertTrue(backup.verify(self.tg, self.state, PW))
        db = sqlite3.connect(self.state / "index.db")
        chunks = json.loads(db.execute("SELECT chunks FROM blobs ORDER BY size DESC").fetchone()[0])
        self.tg.delete(db.execute("SELECT msg_id FROM packs WHERE id = ?", (chunks[0][0],)).fetchone()[0])
        db.close()
        self.assertTrue(backup.restore(self.tg, self.tmp / "partial", PW))  # reports the loss
        self.assertFalse(backup.verify(self.tg, self.state, PW, repair=True))
        self.run_backup()
        self.assertTrue(backup.verify(self.tg, self.state, PW))
        self.assert_restores()


class ProxyTest(unittest.TestCase):
    def test_parse(self):
        self.assertIsNone(backup.parse_proxy(""))
        self.assertEqual(backup.parse_proxy("socks5h://127.0.0.1:10808"), {
            "proxy_type": "socks5", "addr": "127.0.0.1", "port": 10808, "rdns": True})
        p = backup.parse_proxy("http://us%40r:p%3Ass@proxy.lan:8080")
        self.assertEqual((p["proxy_type"], p["username"], p["password"]), ("http", "us@r", "p:ss"))
        for bad in ("127.0.0.1:10808", "socks5h://127.0.0.1", "ftp://h:1", "socks5://h:x"):
            with self.assertRaises(backup.BackupError):
                backup.parse_proxy(bad)


if __name__ == "__main__":
    unittest.main()
