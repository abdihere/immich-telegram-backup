"""Pausing, a vanishing library, notifications, jobs, and the service's triggers and bot."""
import asyncio
import datetime as dt
import json
import shutil
import sqlite3
from unittest import mock

from immich_telegram_backup import BackupError, backup, jobs, service as service_module
from immich_telegram_backup.backup import Busy, LibraryMissing, locked
from immich_telegram_backup.immich import Immich
from immich_telegram_backup.notify import Notifier, save_owner
from immich_telegram_backup.service import Service
from immich_telegram_backup.status import Status

from .test_core import CoreBase

OWNER = 4242


class RecordingNotifier:
    def __init__(self):
        self.sent = []

    async def send(self, level, title, text=""):
        self.sent.append((level, title, text))


class JobTest(CoreBase):
    def setUp(self):
        super().setUp()
        self.config.owner_id = OWNER
        self.notifier = RecordingNotifier()
        self.status = Status(self.state)

    def job_backup(self, **kw):
        return self.run_async(jobs.backup(self.config, self.tg, self.immich, self.notifier, self.status, **kw))

    def job_upload(self):
        return self.run_async(jobs.upload(self.config, self.tg, self.notifier, self.status))

    def test_success_is_notified_and_recorded(self):
        results = self.job_backup()
        self.assertEqual(len(results), 1)
        # the empty .immich marker has the same content as upload/u1/empty: stored once
        self.assertEqual(results[0]["new_files"], results[0]["files"] - 1)
        [(level, title, text)] = self.notifier.sent
        self.assertEqual((level, title), ("success", "Backup complete"))
        self.assertIn("Snapshot 1", text)
        last = self.status.read()["last"]
        self.assertEqual((last["job"], last["result"]), ("backup", "ok"))
        self.assertIsNone(self.status.read()["job"])

    def test_failure_is_notified(self):
        self.tg.fail_after = 2
        with self.assertRaises(BackupError):
            self.job_backup()
        self.assertEqual(self.notifier.sent[0][:2], ("error", "Backup failed"))
        self.assertEqual(self.status.read()["last"]["result"], "failed")

    def test_busy_changes_nothing(self):
        self.status.write(job="restore", phase="downloading")
        with locked(self.state):
            with self.assertRaises(Busy):
                self.job_backup()
        self.assertEqual(self.notifier.sent, [])
        self.assertEqual(self.status.read()["job"], "restore")

    def test_pause_and_resume(self):
        self.job_backup(upload=False)
        self.status.pause()

        async def go():
            task = asyncio.create_task(jobs.upload(self.config, self.tg, self.notifier, self.status))
            for _ in range(200):
                await asyncio.sleep(0.02)
                if self.status.read().get("phase") == "paused":
                    break
            self.assertEqual(self.status.read()["phase"], "paused")
            sent = self.tg.last
            await asyncio.sleep(0.3)
            self.assertEqual(self.tg.last, sent)  # nothing uploaded while paused
            self.status.resume()
            return await task
        self.assertEqual(len(self.run_async(go())), 1)
        self.assert_restores()

    def test_unmounted_library_keeps_files(self):
        self.job_backup(upload=False)
        hidden = self.tmp / "unmounted"
        real_store = backup.Uploader.store
        calls = []

        async def store(uploader, path, *a, **kw):
            calls.append(path)
            if len(calls) == 3:  # the disk goes away in the middle of the upload
                self.lib.rename(hidden)
            return await real_store(uploader, path, *a, **kw)
        with mock.patch.object(backup.Uploader, "store", store):
            with self.assertRaises(LibraryMissing):
                self.job_upload()
        self.assertEqual(self.notifier.sent[-1][0], "warning")
        self.assertEqual(self.status.read()["last"]["result"], "waiting")
        hidden.rename(self.lib)
        self.notifier.sent.clear()
        [result] = self.job_upload()
        self.assertEqual(result["warnings"], [])  # nothing was dropped as "deleted"
        self.assert_restores()


class NotifierTest(CoreBase):
    def test_telegram_and_immich(self):
        self.config.owner_id = OWNER
        notifier = Notifier(self.config, self.tg, self.immich)
        self.run_async(notifier.send("info", "Before /start"))
        self.assertEqual(self.tg.messages, [])  # cannot message the owner yet
        save_owner(self.state, OWNER, 99)
        self.run_async(notifier.send("error", "Backup failed", "network down"))
        [(peer, text)] = self.tg.messages
        self.assertEqual((peer.user_id, peer.access_hash), (OWNER, 99))
        self.assertIn("Backup failed", text)
        self.assertIn("network down", text)
        last = self.fake_immich.notifications[-1]
        self.assertEqual((last["userId"], last["level"], last["type"]), ("user-1", "error", "BackupFailed"))

    def test_repeats_are_suppressed(self):
        self.config.owner_id = OWNER
        save_owner(self.state, OWNER, 99)
        notifier = Notifier(self.config, self.tg, None, repeat_after=3600)
        for _ in range(3):
            self.run_async(notifier.send("error", "Backup failed", "same"))
        self.run_async(notifier.send("success", "Backup complete"))
        self.run_async(notifier.send("success", "Backup complete"))
        self.assertEqual(len(self.tg.messages), 3)  # one error, two successes

    def test_failing_notification_does_not_raise(self):
        self.config.owner_id = OWNER
        save_owner(self.state, OWNER, 99)

        async def broken(peer, text):
            raise ConnectionError("down")
        self.tg.send = broken
        bad_immich = Immich("http://127.0.0.1:9", "x")
        self.run_async(Notifier(self.config, self.tg, bad_immich).send("error", "Backup failed"))


class FakeEvent:
    def __init__(self, sender, text, private=True):
        self.sender_id, self.raw_text, self.is_private = sender, text, private
        self.replies = []

    async def reply(self, text):
        self.replies.append(text)

    async def get_input_sender(self):
        from telethon.tl.types import InputPeerUser
        return InputPeerUser(self.sender_id, 777)


class ServiceTest(CoreBase):
    def setUp(self):
        super().setUp()
        self.config.owner_id = OWNER
        self.svc = Service(self.config)
        self.svc.immich = Immich(self.fake_immich.url, "secret", poll=0.01)
        self.immich = self.svc.immich
        self.svc.tg = self.tg
        self.svc.notifier = RecordingNotifier()
        self.svc.requests.mkdir()
        self.config.verify_every_days = 0  # tested on its own

    def tick(self):
        async def go():
            await self.svc.tick()
            if self.svc.job:
                await self.svc.job
                self.svc.job = None
        self.run_async(go())

    def snapshot_statuses(self):
        db = sqlite3.connect(self.state / "index.db")
        try:
            return db.execute("SELECT status FROM snapshots ORDER BY id").fetchall()
        finally:
            db.close()

    def message(self, text, sender=OWNER):
        event = FakeEvent(sender, text)
        self.run_async(self.svc.on_message(event))
        return event.replies

    def test_nothing_happens_by_default(self):
        self.tick()
        self.assertFalse((self.state / "index.db").exists())
        self.assertEqual(self.fake_immich.dump_count, 0)

    def test_queued_backup_waits_for_immich(self):
        self.fake_immich.down = True
        [reply] = self.message("/backup")
        self.assertIn("Immich is not running", reply)
        self.tick()
        self.assertEqual(self.fake_immich.dump_count, 0)
        self.fake_immich.down = False
        self.tick()
        self.assertEqual(self.snapshot_statuses(), [("complete",)])

    def test_request_file_from_command_line(self):
        (self.svc.requests / "backup").touch()
        self.tick()
        self.assertEqual(self.snapshot_statuses(), [("complete",)])
        self.assertEqual(list(self.svc.requests.iterdir()), [])

    def test_unfinished_upload_resumes_by_itself(self):
        self.backup(upload=False)
        self.tick()
        self.assertEqual(self.snapshot_statuses(), [("complete",)])
        self.config.auto_resume = False
        self.backup(upload=False)
        self.tick()
        self.assertEqual(self.snapshot_statuses(), [("complete",), ("uploading",)])

    def test_failed_upload_waits_before_retrying(self):
        self.backup(upload=False)
        self.tg.fail_after = 0
        self.tick()
        self.tg.fail_after = None
        self.tick()  # too soon to retry
        self.assertEqual(self.snapshot_statuses(), [("uploading",)])
        self.svc.last_failure -= service_module.RETRY_AFTER
        self.tick()
        self.assertEqual(self.snapshot_statuses(), [("complete",)])

    def test_backup_when_immich_comes_up_and_last_is_old(self):
        self.config.backup_after_days = 3
        self.fake_immich.down = True
        self.tick()
        self.fake_immich.down = False
        self.tick()  # came up, no snapshot yet
        self.assertEqual(self.fake_immich.dump_count, 1)
        self.tick()  # still up: no new trigger
        self.fake_immich.down = True
        self.tick()
        self.fake_immich.down = False
        self.tick()  # came up again, but the last backup is fresh
        self.assertEqual(self.fake_immich.dump_count, 1)
        db = sqlite3.connect(self.state / "index.db")
        old = (dt.datetime.now().astimezone() - dt.timedelta(days=4)).isoformat()
        with db:
            db.execute("UPDATE snapshots SET created = ?", (old,))
        db.close()
        self.fake_immich.down = True
        self.tick()
        self.fake_immich.down = False
        self.tick()
        self.assertEqual(self.fake_immich.dump_count, 2)

    def test_daily_backup(self):
        now = dt.datetime.now().astimezone()
        later = now + dt.timedelta(hours=1)
        self.config.daily_at = (later.hour, later.minute)
        if later.date() != now.date():
            self.skipTest("too close to midnight")
        self.tick()
        self.assertEqual(self.fake_immich.dump_count, 0)
        self.config.daily_at = (now.hour, now.minute)
        self.tick()
        self.tick()
        self.assertEqual(self.fake_immich.dump_count, 1)  # once a day

    def test_stale_warning_once_a_day(self):
        self.backup()
        db = sqlite3.connect(self.state / "index.db")
        with db:
            db.execute("UPDATE snapshots SET created = ?",
                       ((dt.datetime.now().astimezone() - dt.timedelta(days=20)).isoformat(),))
        db.close()
        self.tick()
        self.tick()
        warnings = [s for s in self.svc.notifier.sent if s[0] == "warning"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("20 d", warnings[0][1])

    def test_bot_answers_only_its_owner(self):
        self.assertEqual(self.message("/status", sender=1), [])
        self.assertEqual(self.message("/start", sender=1), ["This bot belongs to someone else."])
        self.assertFalse((self.state / "owner.json").exists())
        [reply] = self.message("/start")
        self.assertIn("/backup", reply)
        self.assertEqual(json.loads((self.state / "owner.json").read_text())["access_hash"], 777)

    def test_bot_without_owner_tells_the_id(self):
        self.config.owner_id = 0
        [reply] = self.message("/start", sender=555)
        self.assertIn("TG_OWNER_ID=555", reply)

    def test_bot_commands(self):
        self.assertIn("No complete snapshot yet", self.message("/status")[0])
        self.assertIn("nothing to upload", self.message("/upload")[0])
        self.assertIn("Paused", self.message("/pause")[0])
        self.assertTrue(Status(self.state).paused)
        self.assertIn("Resumed", self.message("/resume")[0])
        self.assertFalse(Status(self.state).paused)
        self.assertIn("Backup started", self.run_async(self._command_and_wait("/backup")))
        status = self.message("/status")[0]
        self.assertIn("Last backup: ok", status)
        self.assertIn("Snapshots: 1", status)
        self.assertIn("/status", self.message("hello")[0])  # anything else: the help

    async def _command_and_wait(self, text):
        event = FakeEvent(OWNER, text)
        await self.svc.on_message(event)
        await self.svc.job  # in the same event loop, or it would be cancelled
        return event.replies[0]

    def test_regular_verify(self):
        self.config.verify_every_days = 7
        self.tick()
        self.assertIsNone(jobs.last_verified(self.config))  # nothing to verify yet
        self.backup()
        self.tick()
        verified = jobs.last_verified(self.config)
        self.assertIsNotNone(verified)
        self.tick()
        self.assertEqual(jobs.last_verified(self.config), verified)  # not again so soon

    def test_verify_command(self):
        self.backup()
        self.assertIn("Verifying", self.run_async(self._command_and_wait("/verify")))
        self.assertIsNotNone(jobs.last_verified(self.config))
        self.assertEqual(self.svc.notifier.sent[-1][0], "success")

    def test_prune_and_confirm_commands(self):
        self.backup()
        self.write("upload/u1/more.jpg", b"more")
        self.backup()
        self.assertIn("No retention policy", self.message("/prune")[0])
        self.config.keep_last = 1
        reply = self.message("/prune")[0]
        self.assertIn("Would remove snapshots 1", reply)
        self.assertIn("/prune yes", reply)
        self.assertEqual(len(self.snapshot_statuses()), 2)
        self.assertIn("Pruning", self.run_async(self._command_and_wait("/prune yes")))
        self.assertEqual(self.snapshot_statuses(), [("complete",)])
        self.assertIn("No snapshot is flagged", self.message("/confirm")[0])
        self.assertIn("not flagged", self.message("/confirm 2")[0])

    def test_flagged_snapshot_listed_and_confirmed(self):
        self.backup()
        db = sqlite3.connect(self.state / "index.db")
        with db:
            db.execute("UPDATE snapshots SET flagged = 'many files are gone'")
        db.close()
        self.config.keep_last = 1
        self.assertIn("/confirm 1", self.message("/confirm")[0])
        self.assertIn("flagged", self.message("/prune yes")[0])
        self.assertIn("confirmed", self.message("/confirm 1")[0])

    def test_auto_prune_after_backup(self):
        self.config.keep_last, self.config.auto_prune = 1, True
        self.backup()
        (self.svc.requests / "backup").touch()
        self.tick()
        self.assertEqual(self.snapshot_statuses(), [("complete",)])
