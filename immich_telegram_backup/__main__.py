"""Command line: python -m immich_telegram_backup COMMAND"""
import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path

from . import BackupError, __version__
from . import config as configuration
from .backup import Uploader, human, locked, make_snapshot, open_state
from .immich import Immich
from .restore import restore
from .telegram import Telegram

log = logging.getLogger("immich_telegram_backup")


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
        log.warning("IMMICH_API_KEY is not set, so backups cannot ask Immich for a database dump")


async def snapshot_cmd(config, upload):
    config.require("passphrase", "immich_api_key")
    immich = Immich(config.immich_url, config.immich_api_key)
    with locked(config.state):
        if (config.state / "index.db").exists() and not upload:
            db, key, mode = await open_state(config)
            await make_snapshot(config, db, immich)
            db.close()
            return []
        async with Telegram(config) as tg:
            db, key, mode = await open_state(config, tg)
            await make_snapshot(config, db, immich)
            warnings = await Uploader(config, db, key, mode, tg).run() if upload else []
            db.close()
            return warnings


async def upload_cmd(config):
    with locked(config.state):
        async with Telegram(config) as tg:
            db, key, mode = await open_state(config, tg)
            warnings = await Uploader(config, db, key, mode, tg).run()
            db.close()
            return warnings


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
    db.close()


async def restore_cmd(config, args):
    config.require_telegram()
    with locked(config.state):
        async with Telegram(config) as tg:
            return await restore(config, tg, args.target, args.snapshot, args.path, args.index)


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
            warnings = asyncio.run(snapshot_cmd(config, upload=args.cmd == "backup"))
            return 2 if warnings else 0
        elif args.cmd == "upload":
            return 2 if asyncio.run(upload_cmd(config)) else 0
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
