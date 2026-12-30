"""Verify, retention (prune), the mass-deletion guard and repairing damaged snapshots."""
import datetime as dt
import sqlite3

from immich_telegram_backup import BackupError, index, jobs, maintenance
from immich_telegram_backup.backup import Uploader, open_state
from immich_telegram_backup.status import Status

from .test_core import CoreBase
from .test_service import RecordingNotifier


class MaintenanceBase(CoreBase):
    def setUp(self):
        super().setUp()
        self.notifier = RecordingNotifier()
        self.status = Status(self.state)

    def verify(self, sample_mb=100):
        self.config.verify_sample_mb = sample_mb
        return self.run_async(jobs.verify(self.config, self.tg, self.notifier, self.status))

    def prune(self):
        return self.run_async(jobs.prune(self.config, self.tg, self.notifier, self.status))

    def msg_of(self, rel):
        return self.db().execute("""SELECT p.msg_id FROM parts p JOIN entries e ON e.content = p.content
            JOIN paths x ON x.id = e.path WHERE x.path = ? ORDER BY p.msg_id DESC""", (rel,)).fetchone()[0]

    def statuses(self):
        return self.db().execute("SELECT id, status FROM snapshots ORDER BY id").fetchall()

    def age_snapshots(self, days):
        """Move snapshot creation times back: {snapshot: days ago}."""
        db = self.db()
        now = dt.datetime.now().astimezone()
        with db:
            for snap, ago in days.items():
                db.execute("UPDATE snapshots SET created = ? WHERE id = ?",
                           ((now - dt.timedelta(days=ago)).isoformat(), snap))


class VerifyTest(MaintenanceBase):
    def test_healthy_backup(self):
        self.backup()
        r = self.verify()
        self.assertEqual((r["missing"], r["damaged"], r["contents"]), (0, 0, 0))
        self.assertGreater(r["sampled"], 3)
        self.assertTrue(r["pinned"])
        self.assertEqual(self.statuses(), [(1, "complete")])
        self.assertEqual(self.notifier.sent[-1][0], "success")
        self.assertIsNotNone(jobs.last_verified(self.config))

    def test_sample_is_limited(self):
        self.backup()
        r = self.verify(sample_mb=0)
        self.assertEqual(r["sampled"], 1)  # always at least one

    def test_missing_message_is_uploaded_again(self):
        self.backup()
        (self.tg.root / str(self.msg_of("upload/u1/a.jpg"))).unlink()
        r = self.verify(sample_mb=0)
        self.assertEqual((r["missing"], r["contents"], r["snapshots"]), (1, 1, [1]))
        self.assertEqual(self.statuses(), [(1, "repairing")])
        self.assertEqual(self.notifier.sent[-1][0], "warning")
        self.assertEqual(jobs.snapshots_summary(self.config)[2], 1)  # counts as unfinished
        self.assertEqual(self.upload(), [])
        self.assertEqual(self.statuses(), [(1, "complete")])
        self.assertEqual(self.verify()["missing"], 0)
        self.assert_restores()

    def test_corrupted_message_found_by_sample(self):
        self.backup()
        path = self.tg.root / str(self.msg_of("upload/u1/ünï 📷.jpg"))
        data = bytearray(path.read_bytes())
        data[-20] ^= 1
        path.write_bytes(bytes(data))
        r = self.verify()  # samples everything
        self.assertEqual((r["missing"], r["damaged"]), (0, 1))
        self.upload()
        self.assert_restores()

    def test_damaged_file_changed_on_disk_is_lost_not_replaced(self):
        self.backup()
        (self.tg.root / str(self.msg_of("upload/u1/a.jpg"))).unlink()
        self.verify(sample_mb=0)
        self.write("upload/u1/a.jpg", b"a newer version")
        warnings = self.upload()
        self.assertEqual(len(warnings), 1)
        self.assertIn("lost", warnings[0])
        self.assertEqual(self.statuses(), [(1, "complete")])
        out, problems = self.restore()
        self.assertEqual(problems, [])
        self.assertFalse((out / "upload/u1/a.jpg").exists())
        self.assertTrue((out / "upload/u1/clip.mp4").exists())

    def test_damaged_dump_is_uploaded_again_while_kept(self):
        self.backup()
        msg = self.db().execute("""SELECT p.msg_id FROM parts p JOIN snapshots s
                                   ON s.dump_content = p.content""").fetchone()[0]
        (self.tg.root / str(msg)).unlink()
        self.verify(sample_mb=0)
        # the local copy was deleted after the upload: the snapshot keeps its files, with a warning
        warnings = self.upload()
        self.assertEqual(len(warnings), 1)
        self.assertIn("dump", warnings[0])

    def test_nothing_uploaded(self):
        self.backup(upload=False)
        with self.assertRaises(BackupError):
            self.verify()
        self.assertEqual(self.notifier.sent[-1][:2], ("error", "Verify failed"))


class RetentionTest(MaintenanceBase):
    def three_snapshots(self):
        self.backup()
        self.write("upload/u1/second.jpg", b"second")
        self.backup()
        (self.lib / "upload/u1/second.jpg").unlink()
        self.write("upload/u1/third.jpg", b"third")
        self.backup()

    def test_keep_forever_by_default(self):
        self.three_snapshots()
        p = self.prune()
        self.assertEqual((p["keep"], p["remove"]), ([1, 2, 3], []))
        self.assertEqual(len(self.statuses()), 3)

    def test_keep_last(self):
        self.three_snapshots()
        self.config.keep_last = 1
        db = self.db()
        msg = self.msg_of("upload/u1/second.jpg")
        before = len(list(self.tg.root.iterdir()))
        preview = maintenance.preview(db, maintenance.keep_policy(self.config))
        # second.jpg and the two dumps; the other files are in snapshot 3 too
        self.assertEqual((preview["remove"], preview["files"]), ([1, 2], 3))
        p = self.prune()
        self.assertEqual(p["remove"], [1, 2])
        self.assertEqual(self.statuses(), [(3, "complete")])
        # those three messages are deleted and a new index is published
        self.assertFalse((self.tg.root / str(msg)).exists())
        self.assertEqual(len(list(self.tg.root.iterdir())), before - 3 + 1)
        self.assertEqual(self.db().execute("SELECT count(*) FROM trash").fetchone()[0], 0)
        self.assert_restores()
        self.assertEqual(self.notifier.sent[-1][1], "Pruned old snapshots")

    def test_new_backup_after_prune_reuploads_nothing_kept(self):
        self.three_snapshots()
        self.config.keep_last = 1
        self.prune()
        sent = self.tg.sent
        self.backup()
        self.assertLess(self.tg.sent - sent, 100_000)  # only the dump and the index

    def test_buckets(self):
        self.three_snapshots()
        self.backup()
        self.age_snapshots({1: 40, 2: 10.5, 3: 10, 4: 0})
        policy = {"last": 0, "daily": 2, "weekly": 0, "monthly": 0, "yearly": 0}
        db = self.db()
        # newest per day: 4 (today) and 3 (10 days ago); 2 is older the same day
        self.assertEqual(maintenance.plan(db, policy), ([3, 4], [1, 2]))
        policy = {"last": 0, "daily": 0, "weekly": 0, "monthly": 3, "yearly": 0}
        kept, removed = maintenance.plan(db, policy)
        self.assertIn(1, kept)
        self.assertIn(4, kept)
        self.assertEqual(maintenance.plan(db, {"last": 1, "daily": 0, "weekly": 0,
                                               "monthly": 0, "yearly": 0}), ([4], [1, 2, 3]))

    def test_unfinished_snapshots_are_kept(self):
        self.three_snapshots()
        self.backup(upload=False)
        self.config.keep_last = 1
        self.prune()
        self.assertEqual(self.statuses(), [(3, "complete"), (4, "uploading")])
        self.upload()
        self.assert_restores()

    def test_trash_is_emptied_after_a_crash(self):
        self.three_snapshots()
        self.config.keep_last = 1
        msg = self.msg_of("upload/u1/second.jpg")

        async def crash(ids):
            raise BackupError("network down")
        self.tg.delete, delete = crash, self.tg.delete
        with self.assertRaises(BackupError):
            self.prune()
        self.assertTrue((self.tg.root / str(msg)).exists())
        self.assertEqual(self.statuses(), [(3, "complete")])  # forgotten already
        self.tg.delete = delete
        self.prune()
        self.assertFalse((self.tg.root / str(msg)).exists())


class GuardTest(MaintenanceBase):
    def setUp(self):
        super().setUp()
        for i in range(40):
            self.write(f"upload/u1/many/{i}.jpg", f"photo {i}".encode())

    def test_mass_deletion_is_flagged_and_stops_pruning(self):
        self.job_backup()
        for i in range(30):
            (self.lib / f"upload/u1/many/{i}.jpg").unlink()
        self.job_backup()
        [(snap, reason)] = maintenance.flagged(self.db())
        self.assertEqual(snap, 2)
        self.assertIn("30 of", reason)
        self.assertTrue(any("mass deletion" in t for _, t, _ in self.notifier.sent))
        self.config.keep_last = 1
        with self.assertRaises(BackupError):
            self.prune()
        self.assertEqual(len(self.statuses()), 2)
        db = self.db()
        maintenance.confirm(db, 2)
        db.close()
        self.prune()
        self.assertEqual(self.statuses(), [(2, "complete")])

    def test_few_deletions_are_fine(self):
        self.job_backup()
        for i in range(3):
            (self.lib / f"upload/u1/many/{i}.jpg").unlink()
        self.job_backup()
        self.assertEqual(maintenance.flagged(self.db()), [])

    def test_guard_off(self):
        self.config.guard_percent = 0
        self.job_backup()
        for i in range(40):
            (self.lib / f"upload/u1/many/{i}.jpg").unlink()
        self.job_backup()
        self.assertEqual(maintenance.flagged(self.db()), [])

    def test_confirm_errors(self):
        self.job_backup()
        db = self.db()
        with self.assertRaises(BackupError):
            maintenance.confirm(db, 1)
        with self.assertRaises(BackupError):
            maintenance.confirm(db, 9)

    def job_backup(self):
        return self.run_async(jobs.backup(self.config, self.tg, self.immich, self.notifier, self.status))


class MigrationTest(MaintenanceBase):
    def test_old_index_gets_new_columns(self):
        path = self.state / "old.db"
        db = sqlite3.connect(path)
        db.execute("""CREATE TABLE snapshots(id INTEGER PRIMARY KEY AUTOINCREMENT, created TEXT NOT NULL,
            status TEXT NOT NULL, dump TEXT NOT NULL, dump_content INTEGER, completed TEXT,
            warnings TEXT NOT NULL DEFAULT '')""")
        db.execute("INSERT INTO snapshots VALUES(1, '2026-01-01T00:00:00+00:00', 'complete', 'd', NULL, NULL, '')")
        db.commit()
        db.close()
        db = index.connect(path)
        self.assertEqual(maintenance.flagged(db), [])
        self.assertEqual(db.execute("SELECT flagged FROM snapshots").fetchall(), [("",)])
        db.execute("SELECT count(*) FROM trash")
        db.close()
        index.connect(path).close()  # a second time changes nothing

