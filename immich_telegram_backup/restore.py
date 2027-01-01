"""Restore a snapshot's files and database dump into a folder."""
import asyncio
import hashlib
import logging
import os
import shutil
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from . import BackupError
from . import index as idx
from .backup import hash_file, human
from .crypto import decrypt_stream

log = logging.getLogger(__name__)

# Immich refuses to start unless these folders contain a .immich file
MARKER_DIRS = ("library", "upload", "profile", "backups", "thumbs", "encoded-video")


async def load_index(config, tg, work, index_msg=None):
    """A private copy of the index in work/: from a given message, the local state or the pin."""
    dest = work / "index.db"
    local = config.state / "index.db"
    if index_msg is None and local.exists():
        with closing(sqlite3.connect(local.resolve().as_uri() + "?mode=ro", uri=True)) as src:
            with closing(sqlite3.connect(dest)) as copy:
                src.backup(copy)
    else:
        msg_id = index_msg or await tg.pinned()
        if not msg_id:
            raise BackupError("no pinned index in the channel; pass --index MESSAGE_ID")
        raw = work / "index.download"
        await tg.download(msg_id, raw)
        idx.import_(raw, config.passphrase, dest)
        raw.unlink()
    db = idx.connect(dest)
    try:
        key, _ = idx.setup(db, config.passphrase, "")
    except Exception:
        db.close()
        raise
    return db, key


def pick_snapshot(db, snapshot=None):
    if snapshot is None:
        row = db.execute("SELECT id FROM snapshots WHERE status = 'complete' ORDER BY id DESC").fetchone()
        if not row:
            raise BackupError("there is no complete snapshot yet")
        return row[0]
    row = db.execute("SELECT status FROM snapshots WHERE id = ?", (snapshot,)).fetchone()
    if not row:
        raise BackupError(f"there is no snapshot {snapshot}")
    if row[0] != "complete":
        log.warning("Snapshot %d is not complete; restoring what was uploaded", snapshot)
    return snapshot


async def fetch(tg, db, key, content, work, expected_sha1=None):
    """Download one content into a file in work/ and check it. Returns the file."""
    sha256, encrypted = db.execute("SELECT sha256, encrypted FROM contents WHERE id = ?", (content,)).fetchone()
    out_path, part_path = work / f"content-{content}", work / "part"
    whole = hashlib.sha256()
    asset = hashlib.sha1() if expected_sha1 is not None else None
    with open(out_path, "wb") as out:
        for n, msg_id, size, part_sha in db.execute(
                "SELECT n, msg_id, size, sha256 FROM parts WHERE content = ? ORDER BY n", (content,)).fetchall():
            await tg.download(msg_id, part_path)

            def unpack():
                class Tee:
                    def __init__(self):
                        self.digest = hashlib.sha256()

                    def write(self, data):
                        self.digest.update(data)
                        whole.update(data)
                        if asset is not None:
                            asset.update(data)
                        out.write(data)

                tee = Tee()
                with open(part_path, "rb") as src:
                    if encrypted:
                        decrypt_stream(key, src, tee)
                    else:
                        while data := src.read(1024 * 1024):
                            tee.write(data)
                return tee.digest.hexdigest()
            if await asyncio.to_thread(unpack) != part_sha:
                raise BackupError(f"part {n} of a file is damaged (message {msg_id})")
            part_path.unlink()
    if whole.hexdigest() != sha256:
        raise BackupError("a restored file does not match its checksum")
    if asset is not None and asset.hexdigest() != expected_sha1:
        raise BackupError("the download does not match Immich's checksum")
    return out_path


async def restore(config, tg, target, snapshot=None, prefix="", index_msg=None):
    """Restore into target, never overwriting a different file. Returns a list of problems."""
    target.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=".restore-", dir=target))
    problems = []
    db = None
    try:
        db, key = await load_index(config, tg, work, index_msg)
        snap = pick_snapshot(db, snapshot)
        dump, dump_content = db.execute(
            "SELECT dump, dump_content FROM snapshots WHERE id = ?", (snap,)).fetchone()
        wanted = {}  # content -> [(dest, size, mtime_ns)]
        rows = db.execute("""SELECT p.path, e.size, e.mtime_ns, e.content, c.complete FROM entries e
            JOIN paths p ON p.id = e.path LEFT JOIN contents c ON c.id = e.content
            WHERE e.snapshot = ? ORDER BY p.path""", (snap,)).fetchall()
        if dump_content:
            rows.append((f"backups/{dump}", None, None, dump_content, 1))
        for rel, size, mtime, content, complete in rows:
            if not rel.startswith(prefix):
                continue
            if not content or not complete:
                problems.append(f"{rel}: was not uploaded")
                continue
            dest = target / rel
            if dest.exists():
                st = dest.stat()
                if (st.st_size, st.st_mtime_ns) == (size, mtime):
                    continue  # restored by an earlier, interrupted run
                sha = db.execute("SELECT sha256 FROM contents WHERE id = ?", (content,)).fetchone()[0]
                if (await asyncio.to_thread(hash_file, dest))[0] != sha:
                    problems.append(f"{rel}: a different file is already there; left untouched")
                continue
            wanted.setdefault(content, []).append((dest, size, mtime))

        total = sum(db.execute("SELECT size FROM contents WHERE id = ?", (c,)).fetchone()[0] for c in wanted)
        log.info("Restoring snapshot %d: %d files, %s to download", snap,
                 sum(map(len, wanted.values())), human(total))
        for i, (content, dests) in enumerate(wanted.items(), 1):
            try:
                path = await fetch(tg, db, key, content, work)
            except BackupError as e:
                problems += [f"{d.relative_to(target)}: {e}" for d, _, _ in dests]
                continue
            for j, (dest, size, mtime) in enumerate(dests):
                dest.parent.mkdir(parents=True, exist_ok=True)
                placing = work / "placing"
                if j == len(dests) - 1:
                    os.replace(path, placing)
                else:
                    shutil.copyfile(path, placing)
                if mtime is not None:
                    os.utime(placing, ns=(mtime, mtime))
                os.replace(placing, dest)
            if i % 100 == 0:
                log.info("%d of %d files restored", i, len(wanted))
        if not prefix:
            for d in MARKER_DIRS:
                (target / d).mkdir(exist_ok=True)
                (target / d / ".immich").touch()
    finally:
        if db is not None:
            db.close()
        shutil.rmtree(work, ignore_errors=True)
    return problems
