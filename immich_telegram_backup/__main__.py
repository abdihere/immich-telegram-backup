"""Command line: python -m immich_telegram_backup COMMAND"""
import argparse
import asyncio
import contextlib
import logging
import os
import sys
import tempfile
from pathlib import Path

from . import BackupError, __version__, heal, jobs, maintenance
from . import config as configuration
from .backup import human, locked
from .immich import Immich
from .notify import Notifier, owner_peer, save_owner
from .restore import load_index, restore
from .status import Status
from .telegram import Telegram

log = logging.getLogger("immich_telegram_backup")


async def wait_for_owner(config, tg, wait=300):
    """A bot can only message someone who wrote to it; wait for the owner's /start."""
    from telethon import events
    done = asyncio.get_running_loop().create_future()

    async def on_message(event):
        if event.is_private and event.sender_id == config.owner_id and not done.done():
            peer = await event.get_input_sender()
            save_owner(config.state, peer.user_id, peer.access_hash)
            await event.reply("Hello! I can message you now.")
            done.set_result(True)

    tg.client.add_event_handler(on_message, events.NewMessage(incoming=True))
    me = await tg.client.get_me()
    log.warning("Send /start to @%s in Telegram now, so it can message you (waiting %d minutes)",
                me.username, wait // 60)
    try:
        await asyncio.wait_for(done, wait)
        log.info("The bot can message you now")
    except asyncio.TimeoutError:
        log.warning("No /start arrived; run check again to retry")
    finally:
        tg.client.remove_event_handler(on_message)


async def check(config):
    """Prove that the bot can upload, download, pin and delete, and that Immich answers."""
    async with Telegram(config) as tg:
        test, back = config.state / "check.up", config.state / "check.down"
        test.write_bytes(os.urandom(1024 * 1024))
        try:
            previous = await tg.pinned()
            msg_id = await tg.upload(test, "check.bin", "Connection check")
            try:
                await tg.download(msg_id, back)
                if test.read_bytes() != back.read_bytes():
                    raise BackupError("the downloaded test file differs from the upload")
                await tg.pin(msg_id)
                if await tg.pinned() != msg_id:
                    raise BackupError("pinning did not work; give the bot the right to pin messages")
            finally:
                await tg.delete([msg_id])
                if previous:
                    await tg.pin(previous)
        finally:
            test.unlink(missing_ok=True)
            back.unlink(missing_ok=True)
    log.info("Telegram works: upload, download, pin and delete")
    if config.immich_api_key:
        immich = Immich(config.immich_url, config.immich_api_key)
        await immich.ping()
        await immich.dumps()
        await immich.call("GET", "/queues/backupDatabase")
        log.info("Immich works: %s answers and the API key has the needed permissions", config.immich_url)
    else:
        immich = None
        log.warning("IMMICH_API_KEY is not set, so backups cannot ask Immich for a database dump")
    async with Telegram(config) as tg:
        if not config.owner_id:
            log.warning("TG_OWNER_ID is not set, so the bot sends no messages. Send /start to the "
                        "bot while the service runs to learn your user ID.")
        elif owner_peer(config) is None:
            await wait_for_owner(config, tg)
        await Notifier(config, tg, immich).send("info", "Test notification from immich-telegram-backup")
    log.info("Sent a test notification to the bot's owner and Immich, where configured")


def immich_client(config):
    return Immich(config.immich_url, config.immich_api_key) if config.immich_api_key else None


async def snapshot_cmd(config, upload):
    config.require("passphrase", "immich_api_key")
    immich, status = immich_client(config), Status(config.state)
    if (config.state / "index.db").exists() and not upload:
        # Only the dump and the file list: fast, and works without Telegram
        await jobs.backup(config, None, immich, Notifier(config, immich=immich), status, upload=False)
        return []
    async with Telegram(config) as tg:
        return await jobs.backup(config, tg, immich, Notifier(config, tg, immich), status, upload=upload)


async def upload_cmd(config):
    async with Telegram(config) as tg:
        results = await jobs.upload(config, tg, Notifier(config, tg, immich_client(config)), Status(config.state))
    if not results:
        log.info("Nothing to upload")
    return results


async def verify_cmd(config):
    async with Telegram(config) as tg:
        report = await jobs.verify(config, tg, Notifier(config, tg, immich_client(config)), Status(config.state))
    print(maintenance.describe_verify(report))
    return report["missing"] or report["damaged"] or not report["pinned"]


def open_index(config):
    from . import index as idx
    if not (config.state / "index.db").exists():
        raise BackupError("there is no local index yet")
    return idx.connect(config.state / "index.db")


async def prune_cmd(config, yes):
    db = open_index(config)
    try:
        p = maintenance.preview(db, maintenance.keep_policy(config))
    finally:
        db.close()
    print(maintenance.describe_preview(p))
    if not yes:
        if p["remove"] or p["files"]:
            print("Nothing was removed. Run `prune --yes` to remove it.")
        return
    if not (p["remove"] or p["files"]):
        return
    async with Telegram(config) as tg:
        await jobs.prune(config, tg, Notifier(config, tg, immich_client(config)), Status(config.state))


def confirm_cmd(config, snapshot):
    with locked(config.state):
        db = open_index(config)
        try:
            maintenance.confirm(db, snapshot)
        finally:
            db.close()
    log.info("Snapshot %d is confirmed; pruning may go ahead", snapshot)


async def serve_cmd(config):
    from .service import Service
    await Service(config).run()


async def status_cmd(config):
    if not (config.state / "index.db").exists():
        print("No local index yet. Run a backup, or a restore to recover it from the channel.")
        return
    from . import index as idx
    db = idx.connect(config.state / "index.db")
    mode = dict(db.execute("SELECT key, value FROM meta")).get("mode", "?")
    print(f"Mode: {mode}")
    rows = db.execute("""SELECT s.id, s.created, s.status, count(e.path), coalesce(sum(e.size), 0),
        sum(CASE WHEN c.complete THEN 1 ELSE 0 END), coalesce(sum(CASE WHEN c.complete THEN e.size END), 0),
        s.warnings
        FROM snapshots s LEFT JOIN entries e ON e.snapshot = s.id LEFT JOIN contents c ON c.id = e.content
        GROUP BY s.id ORDER BY s.id""").fetchall()
    if not rows:
        print("No snapshots yet.")
    for snap, created, status, files, size, done, done_size, warnings in rows:
        line = f"Snapshot {snap}  {created}  {status:9}  {files} files, {human(size)}"
        if status != "complete":
            line += f"  ({done} files, {human(done_size)} uploaded)"
        if warnings:
            line += f"  {len(warnings.splitlines())} warnings"
        print(line)
    stored = db.execute("SELECT count(*), coalesce(sum(size), 0) FROM contents WHERE complete").fetchone()
    print(f"In the channel: {stored[0]} distinct files, {human(stored[1])}")
    for snap, reason in maintenance.flagged(db):
        print(f"Snapshot {snap} is flagged: {reason}. `confirm {snap}` allows pruning again.")
    verified = dict(db.execute("SELECT key, value FROM meta")).get("verified")
    print(f"Last verified: {verified or 'never'}")
    db.close()


async def restore_cmd(config, args):
    config.require_telegram()
    with locked(config.state):
        async with Telegram(config) as tg:
            return await restore(config, tg, args.target, args.snapshot, args.path, args.index)


async def heal_cmd(config, args):
    config.require("passphrase", "immich_api_key")
    if args.yes and not config.library_writable:
        raise BackupError("set LIBRARY_WRITABLE=true to apply repairs")
    immich = immich_client(config)
    with locked(config.state), tempfile.TemporaryDirectory(dir=config.state) as work:
        async with contextlib.AsyncExitStack() as stack:
            tg = None
            if not (config.state / "index.db").exists():
                tg = await stack.enter_async_context(Telegram(config))
            db, key = await load_index(config, tg, Path(work))
            stack.callback(db.close)
            plan = await heal.preview(config, db, immich, args.path, args.reports_only)
            print(heal.describe(plan), flush=True)
            if plan.repairs and args.yes:
                if tg is None:
                    tg = await stack.enter_async_context(Telegram(config))
                repaired = await heal.apply(config, db, key, tg, immich, plan)
                print(f"Repaired {repaired} of {len(plan.repairs)} files.")
            elif plan.repairs:
                print("No files changed. Set LIBRARY_WRITABLE=true and repeat with --yes to apply.")
            return 2 if plan.problems else 0


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("telethon").setLevel(logging.WARNING)
    ap = argparse.ArgumentParser(prog="immich-telegram-backup", description=__doc__)
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="test the Telegram and Immich settings")
    sub.add_parser("backup", help="make a snapshot and upload it")
    sub.add_parser("snapshot", help="only make a snapshot (dump and file list); upload it later")
    sub.add_parser("upload", help="upload unfinished snapshots")
    sub.add_parser("status", help="list snapshots")
    sub.add_parser("verify", help="check that the backup in the channel is complete and readable")
    h = sub.add_parser("heal", help="preview repairs to missing or damaged originals", allow_abbrev=False)
    h.add_argument("--yes", action="store_true", help="apply repairs (requires LIBRARY_WRITABLE=true)")
    h.add_argument("--path", default="", help="only paths starting with this, e.g. upload/<user id>/")
    h.add_argument("--reports-only", action="store_true", help="skip the full comparison with the newest snapshot")
    p = sub.add_parser("prune", help="show what the retention policy (KEEP_*) removes; --yes removes it")
    p.add_argument("--yes", action="store_true", help="really remove it")
    c = sub.add_parser("confirm", help="confirm a snapshot flagged as a mass deletion")
    c.add_argument("snapshot", type=int)
    sub.add_parser("serve", help="run the service: bot commands, automatic backups, resuming uploads")
    r = sub.add_parser("restore", help="restore a snapshot into a folder")
    r.add_argument("target", type=Path)
    r.add_argument("--snapshot", type=int, help="snapshot ID (default: the newest complete one)")
    r.add_argument("--path", default="", help="only paths starting with this, e.g. upload/<user id>/")
    r.add_argument("--index", type=int, help="message ID of an older index in the channel")
    args = ap.parse_args(argv)

    try:
        config = configuration.load()
        config.state.mkdir(parents=True, exist_ok=True)
        if args.cmd == "check":
            asyncio.run(check(config))
        elif args.cmd in ("backup", "snapshot"):
            results = asyncio.run(snapshot_cmd(config, upload=args.cmd == "backup"))
            return 2 if any(r["warnings"] for r in results) else 0
        elif args.cmd == "upload":
            return 2 if any(r["warnings"] for r in asyncio.run(upload_cmd(config))) else 0
        elif args.cmd == "verify":
            return 2 if asyncio.run(verify_cmd(config)) else 0
        elif args.cmd == "heal":
            return asyncio.run(heal_cmd(config, args))
        elif args.cmd == "prune":
            asyncio.run(prune_cmd(config, args.yes))
        elif args.cmd == "confirm":
            confirm_cmd(config, args.snapshot)
        elif args.cmd == "serve":
            asyncio.run(serve_cmd(config))
        elif args.cmd == "status":
            asyncio.run(status_cmd(config))
        elif args.cmd == "restore":
            problems = asyncio.run(restore_cmd(config, args))
            for p in problems:
                log.warning(p)
            log.info("Restore finished%s", f" with {len(problems)} problems" if problems else "")
            return 1 if problems else 0
    except BackupError as e:
        log.error("%s", e)
        return 1
    except KeyboardInterrupt:
        log.warning("Interrupted; run the same command again to continue")
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
