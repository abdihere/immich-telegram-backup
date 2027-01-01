"""The long-running service: Telegram bot commands, automatic backups and resuming uploads."""
import asyncio
import datetime as dt
import fcntl
import logging
import time

from . import BackupError, jobs, maintenance
from . import index as idx
from .backup import Busy, LibraryMissing, human, library_has_files
from .immich import Immich
from .notify import Notifier, owner_peer, save_owner
from .status import Status
from .telegram import Telegram

log = logging.getLogger(__name__)

TICK = 30            # seconds between checks
RETRY_AFTER = 900    # seconds before an automatic retry after a failed upload

COMMANDS = [
    ("status", "What is happening, and the last backups"),
    ("backup", "Make a snapshot and upload it"),
    ("upload", "Continue unfinished uploads"),
    ("pause", "Pause uploading after the current file"),
    ("resume", "Resume uploading"),
    ("verify", "Check the backup in the channel"),
    ("prune", "Show what the retention policy removes; /prune yes removes it"),
    ("confirm", "Confirm a flagged snapshot: /confirm ID"),
    ("help", "List the commands"),
]


def is_locked(state):
    try:
        with open(state / "lock", "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(f, fcntl.LOCK_UN)
        return False
    except BlockingIOError:
        return True


def age(when):
    return jobs.duration((dt.datetime.now().astimezone() - when).total_seconds())


class Service:
    def __init__(self, config):
        self.config = config
        self.status = Status(config.state)
        self.immich = Immich(config.immich_url, config.immich_api_key) if config.immich_api_key else None
        self.requests = config.state / "requests"
        self.tg = self.notifier = None
        self.job = None              # the running asyncio task
        self.queued = None           # (kind, reason) waiting for Immich or the library
        self.wakeup = asyncio.Event()
        self.immich_was_up = None
        self.last_failure = 0.0
        self.daily_done = None       # date of the last daily trigger
        self.stale_warned = None     # date of the last "backup is old" warning

    # ------------------------------------------------------------ main loop

    async def run(self):
        from .web import Dashboard
        with Dashboard(self):
            await self.serve()

    async def serve(self):
        self.requests.mkdir(exist_ok=True)
        async with Telegram(self.config, session="service.session") as tg:
            self.tg = tg
            self.notifier = Notifier(self.config, tg, self.immich, repeat_after=6 * 3600)
            await self.setup_bot()
            log.info("Service running")
            while True:
                try:
                    await self.tick()
                except Exception:
                    log.exception("Unexpected error in the service loop")
                try:
                    await asyncio.wait_for(self.wakeup.wait(), TICK)
                except TimeoutError:
                    pass
                self.wakeup.clear()

    async def immich_up(self):
        if not self.immich:
            return False
        try:
            await self.immich.ping()
            return True
        except BackupError:
            return False

    async def library_ok(self):
        return await asyncio.to_thread(library_has_files, self.config.library, self.config.dirs)

    def busy(self):
        return (self.job and not self.job.done()) or is_locked(self.config.state)

    async def tick(self):
        up = await self.immich_up()
        came_up = up and self.immich_was_up is not True
        self.immich_was_up = up
        for request in sorted(self.requests.iterdir()):
            request.unlink()
            if request.name in ("backup", "upload"):
                self.queued = self.queued or (request.name, "requested from the command line")
        if self.busy():
            return
        lib = await self.library_ok()
        if self.busy():  # a dashboard or bot command may have started during the disk check
            return
        if self.queued:
            kind, reason = self.queued
            if lib and (kind != "backup" or up) or kind in ("verify", "prune"):
                self.queued = None
                self.start(kind, reason)
            return
        count, newest, unfinished = jobs.snapshots_summary(self.config)
        now = dt.datetime.now().astimezone()
        c = self.config
        if up and lib and came_up and c.backup_after_days and (
                newest is None or now - newest > dt.timedelta(days=c.backup_after_days)):
            self.start("backup", "Immich started and the last backup is "
                       + (f"{age(newest)} old" if newest else "missing"))
            return
        if up and lib and c.daily_at and self.daily_done != now.date():
            target = now.replace(hour=c.daily_at[0], minute=c.daily_at[1], second=0, microsecond=0)
            if now >= target:
                self.daily_done = now.date()
                if newest is None or newest < target:
                    self.start("backup", "daily backup")
                    return
        if c.auto_resume and unfinished and lib and time.time() - self.last_failure > RETRY_AFTER:
            self.start("upload", "continuing an unfinished upload")
            return
        verified = jobs.last_verified(c)
        if c.verify_every_days and newest and (verified is None or now - verified > dt.timedelta(
                days=c.verify_every_days)) and time.time() - self.last_failure > RETRY_AFTER:
            self.start("verify", jobs.REGULAR_VERIFY)
            return
        if c.stale_warn_days and newest and self.stale_warned != now.date() and \
                now - newest > dt.timedelta(days=c.stale_warn_days):
            self.stale_warned = now.date()
            await self.notifier.send("warning", f"The last backup is {age(newest)} old",
                                     "Start Immich and send /backup to make a new one.")

    def prune_blocked(self):
        """Automatic pruning waits for unfinished uploads and flagged snapshots."""
        if not any(maintenance.keep_policy(self.config).values()):
            return True
        count, newest, unfinished = jobs.snapshots_summary(self.config)
        db = idx.connect(self.config.state / "index.db")
        try:
            flagged = maintenance.flagged(db)
        finally:
            db.close()
        return bool(unfinished or flagged)

    def start(self, kind, reason, preview=None):
        log.info("Starting %s: %s", kind, reason)

        async def job():
            try:
                if kind == "backup":
                    await jobs.backup(self.config, self.tg, self.immich, self.notifier, self.status,
                                      upload=True, reason=reason)
                elif kind == "upload":
                    await jobs.upload(self.config, self.tg, self.notifier, self.status, reason=reason)
                elif kind == "verify":
                    await jobs.verify(self.config, self.tg, self.notifier, self.status, reason=reason)
                if kind == "prune" or kind in ("backup", "upload") and self.config.auto_prune \
                        and not self.prune_blocked():
                    await jobs.prune(self.config, self.tg, self.notifier, self.status,
                                     reason=reason if kind == "prune" else "after a backup",
                                     preview=preview)
            except Busy:
                log.info("Another job is running; not starting %s", kind)
            except LibraryMissing:
                pass  # resumes by itself when the library is back
            except Exception:
                self.last_failure = time.time()
        self.job = asyncio.create_task(job())

    # ------------------------------------------------------------ bot

    async def setup_bot(self):
        from telethon import events
        from telethon.tl.functions.bots import SetBotCommandsRequest
        from telethon.tl.types import BotCommand, BotCommandScopeDefault
        client = self.tg.client
        client.add_event_handler(self.on_message, events.NewMessage(incoming=True))
        try:
            await client(SetBotCommandsRequest(BotCommandScopeDefault(), "",
                                               [BotCommand(n, d) for n, d in COMMANDS]))
        except Exception as e:
            log.warning("Could not set the bot's command list: %s", e)
        if not self.config.owner_id:
            log.warning("TG_OWNER_ID is not set: send /start to the bot to learn your user ID")
        elif owner_peer(self.config) is None:
            log.warning("Send /start to the bot in Telegram, so it can message you")

    async def on_message(self, event):
        if not event.is_private:
            return
        text = (event.raw_text or "").strip()
        cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
        sender = event.sender_id
        if not self.config.owner_id:
            await event.reply(f"Your Telegram user ID is {sender}.\n\nSet TG_OWNER_ID={sender} in the "
                              "settings and restart the service; then the bot answers you.")
            return
        if sender != self.config.owner_id:
            if cmd == "/start":
                await event.reply("This bot belongs to someone else.")
            return
        peer = await event.get_input_sender()
        if owner_peer(self.config) is None:
            save_owner(self.config.state, peer.user_id, peer.access_hash)
            log.info("Saved the owner's contact; the bot can message them now")
        handler = {
            "/start": self.cmd_start, "/help": self.cmd_help, "/status": self.cmd_status,
            "/backup": self.cmd_backup, "/upload": self.cmd_upload, "/pause": self.cmd_pause,
            "/resume": self.cmd_resume, "/verify": self.cmd_verify, "/prune": self.cmd_prune,
            "/confirm": self.cmd_confirm,
        }.get(cmd, self.cmd_help)
        try:
            reply = await handler(*text.split()[1:2]) if cmd in ("/prune", "/confirm") else await handler()
        except BackupError as e:
            reply = f"That did not work: {e}"
        except Exception as e:
            log.exception("Command %s failed", cmd)
            reply = f"That did not work: {e}"
        await event.reply(reply)

    async def cmd_start(self):
        return ("Hello! I back up Immich to the channel and tell you how it goes.\n\n"
                + await self.cmd_help() + "\n\n" + await self.cmd_status())

    async def cmd_help(self):
        return "\n".join(f"/{n} – {d}" for n, d in COMMANDS)

    async def cmd_status(self):
        s = self.status.read()
        lines = []
        if s.get("job"):
            line = f"Running: {s['job']}"
            if s.get("reason"):
                line += f" ({s['reason']})"
            lines.append(line + ".")
            p = s.get("progress")
            if s.get("phase") == "paused" or self.status.paused:
                lines.append("Paused. /resume to continue.")
            if p:
                lines.append(f"Snapshot {p['snapshot']}: {p['done_files']:,} of {p['files']:,} files, "
                             f"{human(p['done_bytes'])} of {human(p['bytes'])}.")
                if p.get("speed"):
                    left = f", about {jobs.duration(p['left'])} left" if p.get("left") is not None else ""
                    lines.append(f"Uploading at {human(p['speed'])}/s{left}.")
            elif s.get("phase") == "snapshot":
                lines.append("Making the snapshot: database dump and file list.")
        else:
            lines.append("Nothing running." + (" Uploads are paused." if self.status.paused else ""))
        if self.queued:
            lines.append(f"Waiting to start: {self.queued[0]} ({self.queued[1]}).")
        last = s.get("last")
        if last and last.get("finished"):
            when = dt.datetime.fromtimestamp(last["finished"]).astimezone()
            lines.append(f"\nLast {last.get('job')}: {last.get('result')}, {age(when)} ago."
                         + (f"\n{last['error']}" if last.get("error") else ""))
        count, newest, unfinished = jobs.snapshots_summary(self.config)
        lines.append(f"\nSnapshots: {count}" + (f", {unfinished} unfinished" if unfinished else "") + ".")
        lines.append(f"Newest complete: {age(newest)} ago." if newest else "No complete snapshot yet.")
        lines.append(f"Immich: {'running' if await self.immich_up() else 'not reachable'}. "
                     f"Library: {'available' if await self.library_ok() else 'not found'}.")
        return "\n".join(lines)

    async def cmd_backup(self):
        if self.busy():
            return "A job is running already; /status shows it."
        up, lib = await self.immich_up(), await self.library_ok()
        if not (up and lib):
            self.queued = ("backup", "requested in Telegram")
            missing = "Immich is not running" if not up else "the library is not available"
            return f"{missing.capitalize()}; the backup starts as soon as it is."
        self.start("backup", "requested in Telegram")
        return "Backup started. I will message you when it is done."

    async def cmd_upload(self):
        if self.busy():
            return "A job is running already; /status shows it."
        if not jobs.snapshots_summary(self.config)[2]:
            return "There is nothing to upload. /backup makes a new snapshot."
        if not await self.library_ok():
            self.queued = ("upload", "requested in Telegram")
            return "The library is not available; the upload starts as soon as it is."
        self.start("upload", "requested in Telegram")
        return "Upload started."

    async def cmd_pause(self):
        self.status.pause()
        return "Paused. The file being uploaded is finished first. /resume to continue."

    async def cmd_resume(self):
        self.status.resume()
        return "Resumed."

    def _index(self):
        path = self.config.state / "index.db"
        if not path.exists():
            raise BackupError("there is no backup yet")
        return idx.connect(path)

    async def cmd_verify(self):
        if self.busy():
            return "A job is running already; /status shows it."
        self.start("verify", "requested in Telegram")
        return ("Verifying: every message is checked, and a sample of "
                f"{self.config.verify_sample_mb} MB is downloaded and decrypted.")

    async def cmd_prune(self, arg=""):
        db = self._index()
        try:
            p = maintenance.preview(db, maintenance.keep_policy(self.config))
        finally:
            db.close()
        text = maintenance.describe_preview(p)
        if not (p["remove"] or p["files"]) or p["flagged"]:
            return text
        if arg.lower() != "yes":
            return text + "\n\nSend /prune yes to remove it."
        if self.busy():
            return "A job is running already; /status shows it."
        self.start("prune", "requested in Telegram")
        return text + "\n\nPruning."

    async def cmd_confirm(self, arg=""):
        if not arg.isdigit():
            db = self._index()
            try:
                flagged = maintenance.flagged(db)
            finally:
                db.close()
            if not flagged:
                return "No snapshot is flagged."
            return "\n".join(f"Snapshot {s}: {r}. /confirm {s} if that was meant." for s, r in flagged)
        if self.busy():
            return "A job is running; try again when it is done."
        with jobs.locked(self.config.state):
            db = self._index()
            try:
                maintenance.confirm(db, int(arg))
            finally:
                db.close()
        return f"Snapshot {arg} confirmed. Pruning may remove older snapshots again."
