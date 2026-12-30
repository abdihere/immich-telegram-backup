"""Backup and upload jobs with status and notifications, for the command line and the service."""
import contextlib
import datetime as dt
import logging

from . import BackupError
from .backup import LibraryMissing, Uploader, human, locked, make_snapshot, open_state

log = logging.getLogger(__name__)


def duration(seconds):
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds} s"
    d, rest = divmod(seconds, 86400)
    h, rest = divmod(rest, 3600)
    m = rest // 60
    return " ".join(f"{n} {u}" for n, u in ((d, "d"), (h, "h"), (m, "min")) if n) or "0 min"


def describe(result):
    text = (f"Snapshot {result['snapshot']}: {result['files']:,} files, {human(result['bytes'])}.\n"
            f"Uploaded {result['new_files']:,} new files ({human(result['new_bytes'])}) "
            f"in {duration(result['seconds'])}.")
    warnings = result["warnings"]
    if warnings:
        text += f"\n\n{len(warnings)} warnings:\n" + "\n".join(f"• {w}" for w in warnings[:5])
        if len(warnings) > 5:
            text += f"\n… and {len(warnings) - 5} more (see `status`)"
    return text


@contextlib.asynccontextmanager
async def extra_connections(config, tg):
    """More Telegram connections for PARALLEL_UPLOADS; each connection is limited in speed."""
    from .telegram import Telegram
    async with contextlib.AsyncExitStack() as stack:
        extra = []
        if isinstance(tg, Telegram):
            for i in range(2, config.parallel_uploads + 1):
                extra.append(await stack.enter_async_context(Telegram(config, session=f"upload{i}.session")))
        yield extra


async def _report(notifier, results):
    for r in results:
        if r["warnings"]:
            await notifier.send("warning", f"Backup complete with {len(r['warnings'])} warnings", describe(r))
        else:
            await notifier.send("success", "Backup complete", describe(r))


async def _failed(notifier, status, e):
    if isinstance(e, LibraryMissing):
        status.finish("waiting", error=str(e))
        await notifier.send("warning", "Backup paused: the library is not available", str(e))
    else:
        status.finish("failed", error=str(e))
        await notifier.send("error", "Backup failed",
                            f"{e}\n\nWhat was uploaded is kept; the next upload continues from there.")


async def _run(config, status, notifier, job, reason, work):
    """Run work(db, key, mode) under the lock, with status and notifications. Raises Busy,
    without touching the status, if another job is running."""
    with locked(config.state):
        status.start(job, reason)
        try:
            db, key, mode = await open_state(config, work.tg)
            try:
                results = await work(db, key, mode)
            finally:
                db.close()
        except Exception as e:
            if not isinstance(e, BackupError):
                log.exception("Unexpected error")
            await _failed(notifier, status, e)
            raise
        status.finish("ok", results=results)
    await _report(notifier, results)
    return results


async def backup(config, tg, immich, notifier, status, upload=True, reason="manual"):
    """Make a snapshot and, if upload, upload it. Returns the upload results."""
    async def work(db, key, mode):
        status.write(phase="snapshot")
        await make_snapshot(config, db, immich)
        if not upload:
            return []
        async with extra_connections(config, tg) as extra:
            return await Uploader(config, db, key, mode, tg, status, extra).run()
    work.tg = tg
    return await _run(config, status, notifier, "backup" if upload else "snapshot", reason, work)


async def upload(config, tg, notifier, status, reason="manual"):
    """Upload unfinished snapshots. Returns the results (empty if there was nothing to do)."""
    async def work(db, key, mode):
        async with extra_connections(config, tg) as extra:
            return await Uploader(config, db, key, mode, tg, status, extra).run()
    work.tg = tg
    return await _run(config, status, notifier, "upload", reason, work)


def snapshots_summary(config):
    """(count, newest complete snapshot's creation time or None, unfinished count)."""
    from . import index as idx
    path = config.state / "index.db"
    if not path.exists():
        return 0, None, 0
    db = idx.connect(path)
    try:
        count = db.execute("SELECT count(*) FROM snapshots").fetchone()[0]
        newest = db.execute("SELECT max(created) FROM snapshots WHERE status = 'complete'").fetchone()[0]
        unfinished = db.execute("SELECT count(*) FROM snapshots WHERE status = 'uploading'").fetchone()[0]
    finally:
        db.close()
    return count, dt.datetime.fromisoformat(newest) if newest else None, unfinished
