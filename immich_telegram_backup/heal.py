"""Preview and repair missing or corrupt originals in a running Immich library."""
import asyncio
import contextlib
import logging
import os
import stat
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from . import BackupError
from .backup import hash_stream
from .restore import fetch, pick_snapshot

log = logging.getLogger(__name__)


@dataclass
class Repair:
    path: str
    content: int
    sha1: str
    version: tuple | None  # None if the path was missing at preview


@dataclass
class Plan:
    snapshot: int
    repairs: list[Repair] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def allowed(config, rel):
    parts = rel.split("/")
    return (len(parts) > 1 and parts[0] in ("library", "upload", "profile")
            and not any(p in ("", ".", "..", ".immich") or "\0" in p for p in parts)
            and not rel.endswith(".tmp") and any(rel.startswith(d + "/") for d in config.dirs))


@contextlib.contextmanager
def parent(library, rel, create=False):
    """Walk an allowed path from the library without following links, even during placement."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    top, *folders, name = rel.split("/")
    fd = os.open(library, flags)
    try:
        for depth, folder in enumerate([top, *folders]):
            try:
                child = os.open(folder, flags, dir_fd=fd)
            except FileNotFoundError:
                if depth == 0:
                    raise BackupError(f"check the mount for {top}") from None
                if not create:
                    yield None, name
                    return
                os.mkdir(folder, dir_fd=fd)
                child = os.open(folder, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            if depth == 0:
                try:
                    marker = os.stat(".immich", dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    marker = None
                if not marker or not stat.S_ISREG(marker.st_mode):
                    raise BackupError(f"check the mount for {top}, its .immich marker is missing")
        yield fd, name
    finally:
        os.close(fd)


def version(fd, name):
    if fd is None:
        return None
    try:
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode):
        raise BackupError("not a regular file")
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def inspect_file(library, rel):
    with parent(library, rel) as (fd, name):
        before = version(fd, name)
        if before is None:
            return None, None, None
        with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), "rb") as f:
            sha256, sha1 = hash_stream(f)
        if version(fd, name) != before:
            raise BackupError("file changed during the scan")
        return before, sha256, sha1


async def differences(config, db, plan, reports, prefix, reports_only):
    """Hash even when size and mtime match. Silent corruption can leave both intact."""
    paths = {}
    if not reports_only:
        log.info("Comparing the library with snapshot %d", plan.snapshot)
        paths.update(db.execute("""SELECT p.path, c.sha256 FROM entries e
            JOIN paths p ON p.id = e.path JOIN contents c ON c.id = e.content
            WHERE e.snapshot = ?""", (plan.snapshot,)))
    for rel in reports:
        paths.setdefault(rel, None)
    for rel, saved in sorted(paths.items()):
        if not rel.startswith(prefix) or not allowed(config, rel):
            continue
        if "untracked_file" in reports.get(rel, ()):
            plan.skipped.append(f"{rel!r} is untracked in Immich")
            continue
        try:
            before, sha256, sha1 = await asyncio.to_thread(inspect_file, config.library, rel)
        except (BackupError, OSError) as e:
            plan.problems.append(f"{rel!r} could not be checked ({e})")
            continue
        if rel in reports or sha256 != saved:
            yield rel, before, sha1


async def preview(config, db, immich, prefix="", reports_only=False):
    plan = Plan(pick_snapshot(db))
    root = config.media_location + "/"
    reports = {}
    async for kind, path in immich.integrity_reports():
        rel = path.removeprefix(root)
        if not path.startswith(root) or not allowed(config, rel):
            if not prefix:
                plan.skipped.append(f"{path!r} is outside the backed-up media paths ({kind})")
            continue
        reports.setdefault(rel, set()).add(kind)

    sources = None
    async for rel, before, local_sha1 in differences(config, db, plan, reports, prefix, reports_only):
        # A deletion, rename or edit since the snapshot may be intentional. The live
        # database decides whether this path should exist and what it should contain.
        expected = await immich.asset_sha1(root + rel)
        if expected is None:
            plan.skipped.append(f"{rel!r} has no unique active original visible to this API key")
            continue
        if expected == local_sha1:
            continue  # stale report or an intentional change since the snapshot
        if sources is None:
            # Include older paths, but exclude dumps and ambiguous checksums.
            sources = dict(db.execute("""SELECT sha1, min(id) FROM contents WHERE complete
                AND id IN (SELECT content FROM entries WHERE content IS NOT NULL)
                GROUP BY sha1 HAVING count(*) = 1"""))
        if expected not in sources:
            plan.problems.append(f"{rel!r} has no unique complete backup matching Immich's checksum")
            continue
        plan.repairs.append(Repair(rel, sources[expected], expected, before))
    return plan


def describe(plan):
    lines = [f"Snapshot {plan.snapshot}. {len(plan.repairs)} to repair, "
             f"{len(plan.skipped)} skipped, {len(plan.problems)} problems."]
    for item in plan.repairs:
        action = "Restore missing" if item.version is None else "Quarantine and replace damaged"
        lines.append(f"{action} file {item.path!r}")
    lines.extend(f"Skip {reason}" for reason in plan.skipped)
    lines.extend(f"Problem with {reason}" for reason in plan.problems)
    return "\n".join(lines)


def place(library, repair, staged, quarantine):
    """Keep damaged bytes in a new private directory and never clobber a new arrival."""
    saved = None
    if repair.version is not None:
        saved = quarantine / repair.path
        saved.parent.mkdir(parents=True, exist_ok=True)
        # Check hard link support in the private staging directory before moving anything.
        os.link(staged, staged.with_suffix(".check"))
    with parent(library, repair.path, create=True) as (fd, name):
        if version(fd, name) != repair.version:
            raise BackupError("file changed during repair, left untouched")
        if saved is not None:
            os.rename(name, saved, src_dir_fd=fd)
        try:
            os.link(staged, name, dst_dir_fd=fd)
        except OSError:
            if saved is not None:
                # If a different file arrived, leave it and the quarantined copy intact.
                with contextlib.suppress(FileExistsError):
                    os.link(saved, name, dst_dir_fd=fd)
            raise


async def apply(config, db, key, tg, immich, plan):
    """Download and verify each replacement before touching the original."""
    if not config.library_writable:
        raise BackupError("set LIBRARY_WRITABLE=true to apply repairs")
    repaired, quarantine = 0, None
    for item in plan.repairs:
        try:
            with tempfile.TemporaryDirectory(prefix=".heal-", dir=config.library) as work:
                staged = await fetch(tg, db, key, item.content, Path(work), expected_sha1=item.sha1)
                if await immich.asset_sha1(config.media_location + "/" + item.path) != item.sha1:
                    raise BackupError("Immich's asset changed during repair")
                if item.version is not None and quarantine is None:
                    quarantine = Path(tempfile.mkdtemp(prefix=".immich-quarantine-", dir=config.library))
                    log.info("Quarantine under UPLOAD_LOCATION/%s", quarantine.name)
                place(config.library, item, staged, quarantine)
                repaired += 1
                log.info("Repaired %r", item.path)
        except (BackupError, OSError) as e:
            problem = f"{item.path!r} could not be repaired ({e})"
            plan.problems.append(problem)
            log.warning("%s", problem)
    return repaired
