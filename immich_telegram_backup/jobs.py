"""Jobs with status and notifications, for the command line and the service: backup, upload,
verify and prune."""
import contextlib
import datetime as dt
import logging

from . import BackupError, maintenance
from .backup import LibraryMissing, Uploader, human, locked, make_snapshot, now, open_state

log = logging.getLogger(__name__)

REGULAR_VERIFY = "regular check"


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
        if "snapshot" not in r:
            continue
        if r["warnings"]:
            await notifier.send("warning", f"Backup complete with {len(r['warnings'])} warnings", describe(r))
        else:
            await notifier.send("success", "Backup complete", describe(r))


async def _failed(notifier, status, e, job="backup"):
    if job in ("verify", "prune"):
        status.finish("failed", error=str(e))
        await notifier.send("error", f"{job.capitalize()} failed", str(e))
    elif isinstance(e, LibraryMissing):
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
            await _failed(notifier, status, e, job)
            raise
        status.finish("ok", results=results)
    if job in ("backup", "snapshot", "upload"):
        await _report(notifier, results)
    return results


async def _flagged(notifier, db, snap):
    reason = db.execute("SELECT flagged FROM snapshots WHERE id = ?", (snap,)).fetchone()[0]
    if reason:
        await notifier.send(
            "warning", f"Snapshot {snap} looks like a mass deletion",
            f"{reason}. The snapshot is kept, but pruning is stopped until you confirm it: "
            f"/confirm {snap} in Telegram, or `immich-backup confirm {snap}`. If the files were "
            "deleted by mistake, restore them from an older snapshot.")


async def backup(config, tg, immich, notifier, status, upload=True, reason="manual"):
    """Make a snapshot and, if upload, upload it. Returns the upload results."""
    async def work(db, key, mode):
        status.write(phase="snapshot")
        snap = await make_snapshot(config, db, immich)
        await _flagged(notifier, db, snap)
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


async def verify(config, tg, notifier, status, reason="manual"):
    """Check the channel. Returns the report; damage is a warning notification."""
    async def work(db, key, mode):
        status.write(phase="verify")
        report = await maintenance.verify(config, db, key, tg, config.verify_sample_mb * 1024 ** 2)
        with db:
            db.execute("INSERT OR REPLACE INTO meta VALUES('verified', ?)", (now(),))
        text = maintenance.describe_verify(report)
        if report["missing"] or report["damaged"] or not report["pinned"]:
            await notifier.send("warning", "Verify found problems", text)
        elif reason == REGULAR_VERIFY:
            log.info("Verify: everything is fine")  # no message every week
        else:
            await notifier.send("success", "Verify: the backup is fine", text)
        return report
    work.tg = tg
    return await _run(config, status, notifier, "verify", reason, work)


async def prune(config, tg, notifier, status, reason="manual", preview=None):
    """Apply the retention policy. Returns the preview that was applied."""
    async def work(db, key, mode):
        status.write(phase="prune")
        if preview is not None and maintenance.preview(db, maintenance.keep_policy(config)) != preview:
            raise BackupError("the retention plan changed, preview it again")
        uploader = Uploader(config, db, key, mode, tg)
        latest = db.execute("SELECT max(id) FROM snapshots WHERE status = 'complete'").fetchone()[0]
        p = await maintenance.prune(config, db, tg, maintenance.keep_policy(config),
                                    lambda: uploader.publish_index(latest))
        if p["remove"] or p["files"]:
            await notifier.send("success", "Pruned old snapshots",
                                f"Removed snapshots {', '.join(map(str, p['remove'])) or 'none'}; "
                                f"freed {p['files']:,} files ({human(p['bytes'])}).")
        return p
    work.tg = tg
    return await _run(config, status, notifier, "prune", reason, work)


def last_verified(config):
    """When the channel was last verified, or None."""
    from . import index as idx
    path = config.state / "index.db"
    if not path.exists():
        return None
    db = idx.connect(path)
    try:
        row = db.execute("SELECT value FROM meta WHERE key = 'verified'").fetchone()
    finally:
        db.close()
    return dt.datetime.fromisoformat(row[0]) if row else None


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
        unfinished = db.execute("SELECT count(*) FROM snapshots WHERE status IN ('uploading', 'repairing')").fetchone()[0]
    finally:
        db.close()
    return count, dt.datetime.fromisoformat(newest) if newest else None, unfinished
