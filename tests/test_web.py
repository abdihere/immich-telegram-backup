"""Dashboard HTTP and job tests against local fakes."""
import asyncio
import base64
import hashlib
import http.client
import json
import logging
import socket
import unittest

from immich_telegram_backup import BackupError, config
from immich_telegram_backup.backup import locked
from immich_telegram_backup.service import Service
from immich_telegram_backup.web import Dashboard

from .test_core import CoreBase
from .test_service import RecordingNotifier


class WebConfigTest(unittest.TestCase):
    def test_local_by_default_and_disabled(self):
        c = config.load({})
        self.assertEqual((c.web_host, c.web_port), ("127.0.0.1", 8283))
        self.assertFalse(c.web_allow_heal)
        with Dashboard(Service(config.load({"WEB_PORT": "0"}))) as dash:
            self.assertIsNone(dash.server)

    def test_lan_requires_password(self):
        c = config.load({"WEB_HOST": "0.0.0.0", "WEB_PASSWORD": "   "})
        with self.assertRaisesRegex(BackupError, "WEB_PASSWORD"), Dashboard(Service(c)):
            self.fail("should not bind")
        with self.assertRaisesRegex(BackupError, "WEB_PORT"), Dashboard(Service(config.Config(web_port=-1))):
            self.fail("invalid port")


class WebTest(CoreBase):
    def setUp(self):
        super().setUp()
        self.service = Service(self.config)
        self.service.immich = self.immich
        self.service.tg = self.tg
        self.service.notifier = RecordingNotifier()
        self.service.requests.mkdir()
        self.dash = Dashboard(self.service)

    def listen(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.config.web_port = sock.getsockname()[1]
        return self.dash

    async def request(self, path="/api", data=None, headers=None, code=200):
        def send():
            conn = http.client.HTTPConnection("127.0.0.1", self.config.web_port, timeout=5)
            try:
                conn.request("GET" if data is None else "POST", path,
                             None if data is None else json.dumps(data),
                             headers if headers is not None else {"X-Backup": "dashboard"})
                response = conn.getresponse()
                body = response.read().decode()
                self.assertEqual(response.status, code, body)
                self.assertEqual(response.getheader("Cache-Control"), "no-store")
                return body
            finally:
                conn.close()
        return await asyncio.to_thread(send)

    def test_http_assets_and_actions(self):
        async def run():
            with self.listen():
                self.assertIn("Immich Backup", await self.request("/"))
                self.assertIn("refresh()", await self.request("/app.js"))
                self.assertIn(".hero", await self.request("/style.css"))
                await self.request("/other", code=404)
                await self.request(headers={"Host": "example.test"}, code=403)
                await self.request(data={"action": "pause"}, headers={}, code=403)
                self.assertFalse(self.service.status.paused)
                await self.request(data={"action": "pause"})
                logging.getLogger("immich_telegram_backup").warning("activity check")
                state = json.loads(await self.request())
                self.assertTrue(state["paused"])
                self.assertIn("activity check", state["logs"][0])
                self.assertEqual(state["snapshots"], [])
                await self.request(data={"action": "resume"})
                self.assertFalse(self.service.status.paused)
                await self.request(data={"action": "other"}, code=400)
                await self.request(data=[], code=400)
            self.assertNotIn(self.dash.events, logging.getLogger("immich_telegram_backup").handlers)
        self.run_async(run())

    def test_password_covers_assets_and_api(self):
        self.config.web_password = "sample-password"
        encoded = base64.b64encode(b"admin:sample-password").decode()
        headers = {"Authorization": "Basic " + encoded, "X-Backup": "dashboard"}

        async def run():
            with self.listen():
                await self.request("/", code=401)
                await self.request(data={"action": "pause"}, code=401)
                await self.request(headers={"Authorization": "Basic bad"}, code=401)
                self.assertFalse(self.service.status.paused)
                self.assertIn("Immich Backup", await self.request("/", headers=headers))
                body = await self.request(headers=headers)
                self.assertNotIn(self.config.web_password, body)
                self.assertNotIn(self.config.passphrase, body)
        self.run_async(run())

    def test_backup_waits_for_immich_and_verify_shows_result(self):
        async def run():
            self.fake_immich.down = True
            await self.dash.command({"action": "backup"})
            self.assertTrue(self.service.wakeup.is_set())
            await self.service.tick()
            self.assertEqual((await self.dash.state())["queued"], "backup")
            self.fake_immich.down = False
            await self.service.tick()
            await self.service.job
            state = await self.dash.state()
            self.assertTrue(state["encrypted"])
            self.assertEqual(state["snapshots"][0]["status"], "complete")
            self.assertEqual(state["snapshots"][0]["files"], 7)
            await self.dash.command({"action": "verify"})
            await self.service.job
            state = await self.dash.state()
            self.assertIsNotNone(state["verified"])
            self.assertIn("messages checked", state["last"])
        self.run_async(run())

    def test_lost_disk_and_busy(self):
        self.backup(upload=False)
        self.lib.rename(self.tmp / "offline")

        async def run():
            await self.dash.command({"action": "upload"})
            await self.service.tick()
            self.assertIsNone(self.service.job)
            self.assertEqual(self.service.queued[0], "upload")
            with locked(self.state):
                self.service.status.start("upload")
                self.service.status.write(progress={"speed": 101})
                self.assertEqual((await self.dash.state())["progress"]["speed"], 101)
                with self.assertRaisesRegex(BackupError, "running"):
                    await self.dash.command({"action": "verify"})
                await self.dash.command({"action": "pause"})
                self.assertTrue(self.service.status.paused)
        self.run_async(run())

    def test_restore_only_to_a_new_state_folder(self):
        self.backup()

        async def run():
            with self.assertRaises(BackupError):
                await self.dash.command({"action": "restore", "snapshot": 999})
            await self.dash.command({"action": "restore", "snapshot": 1, "target": str(self.lib)})
            await self.service.job
            [folder] = self.state.glob("restore-1-*")
            self.assertIn(folder.name, self.dash.result)
            self.assertEqual(self.tree(folder), self.tree(self.lib))
        self.run_async(run())

    def test_restore_without_local_index(self):
        self.backup()
        (self.state / "index.db").unlink()

        async def run():
            self.assertFalse((await self.dash.state())["localIndex"])
            await self.dash.command({"action": "restore_latest"})
            await self.service.job
            [folder] = self.state.glob("restore-latest-*")
            self.assertEqual(self.tree(folder), self.tree(self.lib))
            self.assertFalse((self.state / "index.db").exists())
        self.run_async(run())

    def test_repairs_require_opt_in_and_current_preview(self):
        self.write("library/.immich", b"")
        self.write("profile/.immich", b"")
        self.backup()
        path = self.lib / "upload/u1/a.jpg"
        data = path.read_bytes()
        self.fake_immich.assets.append({"originalPath": "/data/upload/u1/a.jpg", "libraryId": None,
                                        "isTrashed": False, "checksum": base64.b64encode(
                                            hashlib.sha1(data).digest()).decode()})
        path.unlink()

        async def run():
            await self.dash.command({"action": "scan"})
            await self.service.job
            self.assertIsNone((await self.dash.state())["healToken"])
            self.config.library_writable = True
            with self.assertRaisesRegex(BackupError, "disabled"):
                await self.dash.command({"action": "heal"})
            self.config.web_allow_heal = True
            await self.dash.command({"action": "scan"})
            await self.service.job
            cmd = {"action": "heal", "token": (await self.dash.state())["healToken"]}
            self.assertTrue(cmd["token"])
            self.assertFalse(path.exists())
            await self.dash.command(cmd)
            await self.service.job
            self.assertEqual(path.read_bytes(), data)
            with self.assertRaisesRegex(BackupError, "preview"):
                await self.dash.command(cmd)
        self.run_async(run())

    def test_pruning_checks_the_preview_under_lock(self):
        self.backup()
        self.backup()
        self.config.keep_last = 1

        async def run():
            with self.assertRaisesRegex(BackupError, "preview"):
                await self.dash.command({"action": "prune"})
            preview = await self.dash.command({"action": "preview"})
            self.config.keep_last = 2
            await self.dash.command({"action": "prune", "token": preview["token"]})
            await self.service.job
            state = await self.dash.state()
            self.assertIn("plan changed", state["last"])
            self.assertEqual(len(state["snapshots"]), 2)
            self.config.keep_last = 1
            preview = await self.dash.command({"action": "preview"})
            await self.dash.command({"action": "prune", "token": preview["token"]})
            await self.service.job
            self.assertEqual(len((await self.dash.state())["snapshots"]), 1)
        self.run_async(run())
