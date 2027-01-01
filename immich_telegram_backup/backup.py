"""Snapshots: a database dump plus every file in the library, uploaded one message per file."""
import asyncio
import collections
import contextlib
import datetime as dt
import fcntl
import hashlib
import logging
import os
import secrets
import shutil
import time
from pathlib import Path

from . import BackupError
from . import index as idx
from .crypto import encrypt_stream
from .status import Status

log = logging.getLogger(__name__)

PART_SIZE = 1024**3     # plaintext bytes per message; Telegram's limit for bots is 2 GB
INDEX_EVERY = 3600      # during long uploads, also publish the index this often (seconds)
PROGRESS_EVERY = 60     # seconds between progress lines in the log
GUARD_MIN_FILES = 20    # the mass-deletion guard ignores fewer missing files than this


def now():
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def human(n):
    for unit in ("B", "KiB", "MiB", "GiB"):
        if abs(n) < 1024:
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024
    return f"{n:.1f} TiB"


class Busy(BackupError):
    """Another job holds the lock."""


@contextlib.contextmanager
def locked(state):
    with open(state / "lock", "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Busy("another backup, upload or restore is already running") from None
        yield


async def open_state(config, tg=None):
    """Open the local index, first recovering it from the pinned message if there is none.
    Returns (db, key, mode)."""
    path = config.state / "index.db"
    if not path.exists():
        if tg is None:
            raise BackupError("no local index; connect to Telegram to recover it")
        msg_id = await tg.pinned()
        if msg_id:
            log.info("No local index; recovering it from pinned message %d", msg_id)
            raw = config.state / "index.download"
            try:
                await tg.download(msg_id, raw)
                idx.import_(raw, config.passphrase, path)
            finally:
                raw.unlink(missing_ok=True)
    db = idx.connect(path)
    try:
        key, mode = idx.setup(db, config.passphrase, config.mode)
    except Exception:
        db.close()
        raise
    return db, key, mode


class LibraryMissing(BackupError):
    """The library folder disappeared (disk unmounted); nothing is lost, continue later."""


def library_has_files(library, dirs):
    """Quick check that the library is mounted: is there any file besides Immich's markers?"""
    for name in dirs:
        if (library / name).is_dir():
            for _, _, names in os.walk(library / name):
                if any(n != ".immich" for n in names):
                    return True
    return False


def scan(library, dirs):
    """Every regular file to back up, as (relative path, size, mtime_ns)."""
    def fail(error):
        raise BackupError(f"cannot read {error.filename}: {error.strerror}")  # never mistake for deletions

    out = []
    for name in dirs:
        top = library / name
        if not top.is_dir():
            log.warning("Folder %s does not exist, skipping", top)
            continue
        for folder, _, names in os.walk(top, onerror=fail):
            for n in names:
                path = Path(folder, n)
                if n.endswith(".tmp") or path.is_symlink():
                    continue
                try:
                    st = path.stat()
                except FileNotFoundError:
                    continue
                if path.is_file():
                    out.append((str(path.relative_to(library)), st.st_size, st.st_mtime_ns))
    return sorted(out)


async def make_snapshot(config, db, immich):
    """Dump the database through Immich, then record every file. Returns the snapshot ID.
    Immich writes an asset's file before its database row, so every asset in the dump is on
    disk by the time the scan runs; files added since are harmless extras."""
    if not await asyncio.to_thread(library_has_files, config.library, config.dirs):
        raise LibraryMissing(f"no files under {config.library}; is the library mounted?")
    await immich.ping()
    name = await immich.make_dump(config.dump_timeout)
    log.info("Database dump %s is ready; scanning the library", name)
    src = config.library / "backups" / name
    if not src.is_file():
        raise BackupError(f"Immich wrote {name}, but it is not in {src.parent}: is LIBRARY "
                          "the folder Immich calls UPLOAD_LOCATION?")
    dumps = config.state / "dumps"
    dumps.mkdir(exist_ok=True)
    await asyncio.to_thread(shutil.copyfile, src, dumps / name)
    files = await asyncio.to_thread(scan, config.library, config.dirs)

    with db:
        # A newer snapshot covers everything an unfinished one had.
        for old, old_dump in db.execute(
                "SELECT id, dump FROM snapshots WHERE status = 'uploading'").fetchall():
            db.execute("DELETE FROM entries WHERE snapshot = ?", (old,))
            db.execute("DELETE FROM snapshots WHERE id = ?", (old,))
            if old_dump != name:
                (dumps / old_dump).unlink(missing_ok=True)
            log.info("Snapshot %d was not finished; snapshot replacing it covers it", old)
        snap = db.execute("INSERT INTO snapshots(created, status, dump) VALUES(?, 'uploading', ?)",
                          (now(), name)).lastrowid
        cache = {p: (s, m, c) for p, s, m, c in db.execute(
            "SELECT p.path, h.size, h.mtime_ns, h.content FROM hashcache h JOIN paths p ON p.id = h.path")}
        rows = []
        for rel, size, mtime in files:
            hit = cache.get(rel)
            rows.append((snap, idx.path_id(db, rel), size, mtime,
                         hit[2] if hit and hit[:2] == (size, mtime) else None))
        db.executemany("INSERT INTO entries VALUES(?, ?, ?, ?, ?)", rows)
        reason = guard(db, snap, config.guard_percent)
        if reason:
            db.execute("UPDATE snapshots SET flagged = ? WHERE id = ?", (reason, snap))
    total = sum(f[1] for f in files)
    log.info("Snapshot %d: %d files, %s, database dump %s", snap, len(files), human(total), name)
    if reason:
        log.warning("Snapshot %d is flagged: %s. Pruning is stopped until it is confirmed.", snap, reason)
    return snap


def guard(db, snap, percent):
    """Why a snapshot looks like a mass deletion, compared with the newest complete one, or ''."""
    if not percent:
        return ""
    prev = db.execute("SELECT max(id) FROM snapshots WHERE status = 'complete' AND id < ?", (snap,)).fetchone()[0]
    if prev is None:
        return ""
    before = db.execute("SELECT count(*) FROM entries WHERE snapshot = ?", (prev,)).fetchone()[0]
    gone = db.execute("""SELECT count(*) FROM entries WHERE snapshot = ? AND path NOT IN
                         (SELECT path FROM entries WHERE snapshot = ?)""", (prev, snap)).fetchone()[0]
    if gone >= GUARD_MIN_FILES and gone * 100 > before * percent:
        return f"{gone:,} of {before:,} files of snapshot {prev} are gone ({gone * 100 // before}%)"
    return ""


class FileChanged(Exception):
    pass


def hash_file(path):
    with open(path, "rb") as f:
        return hash_stream(f)


def hash_stream(f):
    sha256, sha1 = hashlib.sha256(), hashlib.sha1()
    while data := f.read(1024 * 1024):
        sha256.update(data)
        sha1.update(data)
    return sha256.hexdigest(), sha1.hexdigest()


class Progress:
    def __init__(self, snap, files, size, status):
        self.snap, self.files, self.size, self.status = snap, files, size, status
        self.done_files = self.done_bytes = self.sent = 0
        self.started = self.last_log = self.last_write = time.monotonic()
        self.write()

    def file_done(self, size):
        self.done_files += 1
        self.done_bytes += size
        self.report()

    def numbers(self):
        elapsed = max(time.monotonic() - self.started, 1)
        speed = self.sent / elapsed
        left = (self.size - self.done_bytes) / speed if speed else None
        return speed, left

    def write(self):
        speed, left = self.numbers()
        self.status.write(phase="uploading", progress={
            "snapshot": self.snap, "files": self.files, "done_files": self.done_files,
            "bytes": self.size, "done_bytes": self.done_bytes, "speed": speed, "left": left})

    def report(self):
        t = time.monotonic()
        if t - self.last_write >= 5:
            self.last_write = t
            self.write()
        if t - self.last_log >= PROGRESS_EVERY:
            self.last_log = t
            speed, left = self.numbers()
            log.info("%d of %d files, %s of %s; uploading at %s/s%s",
                     self.done_files, self.files, human(self.done_bytes), human(self.size), human(speed),
                     f", about {dt.timedelta(seconds=int(left))} left" if left is not None else "")


class Limiter:
    """Caps the upload speed shared by all connections (bytes per second)."""

    def __init__(self, rate):
        self.rate, self.allowance, self.last = rate, 0.0, time.monotonic()

    async def consume(self, n):
        t = time.monotonic()
        self.allowance = min(self.rate, self.allowance + (t - self.last) * self.rate)
        self.last = t
        self.allowance -= n
        if self.allowance < 0:
            await asyncio.sleep(-self.allowance / self.rate)


class Uploader:
    def __init__(self, config, db, key, mode, tg, status=None, extra=()):
        """extra: more Telegram connections, to upload several files at once."""
        self.config, self.db, self.key, self.mode, self.tg = config, db, key, mode, tg
        self.status = status or Status(config.state)
        self.tmp = config.state / "upload.tmp"
        self.workers = [(tg, self.tmp)] + [(c, config.state / f"upload{i}.tmp") for i, c in enumerate(extra, 2)]
        self.locks = collections.defaultdict(asyncio.Lock)  # per content, across workers
        self.limiter = Limiter(config.upload_limit * 1024) if config.upload_limit else None
        self.progress = None
        self.new_files = self.new_bytes = 0
        # Immich keeps a .immich file in each of its folders: if they vanish, the disk is gone
        self.markers = [m for d in config.dirs if (m := config.library / d / ".immich").exists()]
        self.tops = [config.library / d for d in config.dirs if (config.library / d).is_dir()]

    def check_library(self):
        if not all(m.exists() for m in self.markers) or not all(t.is_dir() for t in self.tops):
            raise LibraryMissing(f"the library at {self.config.library} disappeared (disk unmounted?); "
                                 "the upload continues from here when it is back")

    async def wait_while_paused(self):
        if self.status.paused:
            log.info("Paused")
            self.status.write(phase="paused")
            while self.status.paused:
                await asyncio.sleep(2)
            log.info("Resumed")
            self.status.write(phase="uploading")

    def _on_bytes(self):
        last = [0]

        async def callback(sent, total):
            delta, last[0] = sent - last[0], sent
            if self.progress:
                self.progress.sent += delta
                self.progress.report()
            if self.limiter:
                await self.limiter.consume(delta)
        return callback

    async def store(self, path, name, caption="", encrypt=None, worker=None):
        """Make sure the content of path is in the channel. Returns its content ID."""
        conn, tmp = worker or self.workers[0]
        for attempt in range(3):
            st = path.stat()
            sha256, sha1 = await asyncio.to_thread(hash_file, path)
            async with self.locks[sha256]:  # another worker may be storing the same content
                row = self.db.execute("SELECT id, complete FROM contents WHERE sha256 = ?", (sha256,)).fetchone()
                if row and row[1]:
                    return row[0]
                if row:
                    content = row[0]
                else:
                    with self.db:
                        content = self.db.execute(
                            "INSERT INTO contents(sha256, sha1, size, encrypted) VALUES(?, ?, ?, ?)",
                            (sha256, sha1, st.st_size, int(self.mode == "encrypted" if encrypt is None
                                                           else encrypt))).lastrowid
                try:
                    await self._upload_parts(path, st, content, name, caption, conn, tmp)
                    self.new_files += 1
                    self.new_bytes += st.st_size
                except FileChanged:
                    log.warning("%s changed while it was uploaded; trying again", path)
                    continue
                with self.db:
                    self.db.execute("UPDATE contents SET complete = 1 WHERE id = ?", (content,))
                return content
        raise FileChanged(path)

    async def _upload_parts(self, path, st, content, name, caption, conn, tmp):
        encrypted, whole = self.db.execute(
            "SELECT encrypted, sha256 FROM contents WHERE id = ?", (content,)).fetchone()
        done = {n for n, in self.db.execute("SELECT n FROM parts WHERE content = ?", (content,))}
        count = max(1, -(-st.st_size // PART_SIZE))
        for n in range(count):
            if n in done:
                continue
            offset, length = n * PART_SIZE, min(PART_SIZE, st.st_size - n * PART_SIZE)
            if encrypted:
                part_name = f"{secrets.token_hex(8)}.bin"
                part_caption = ""
            else:
                part_name = name if count == 1 else f"{name}.part{n + 1:03d}of{count:03d}"
                part_caption = caption

            def prepare():
                with open(path, "rb") as src:
                    src.seek(offset)
                    if encrypted:
                        with open(tmp, "wb") as out:
                            return encrypt_stream(self.key, src, out, length), tmp
                    if count == 1:
                        return hashlib.file_digest(src, "sha256").hexdigest(), path
                    digest = hashlib.sha256()
                    with open(tmp, "wb") as out:
                        left = length
                        while left:
                            data = src.read(min(1024 * 1024, left))
                            if not data:
                                raise FileChanged(path)
                            digest.update(data)
                            out.write(data)
                            left -= len(data)
                    return digest.hexdigest(), tmp

            try:
                sha, upload_path = await asyncio.to_thread(prepare)
            except BackupError:
                raise FileChanged(path) from None
            self._unchanged(path, st)
            if count == 1 and sha != whole:
                raise FileChanged(path)
            msg_id = await conn.upload(upload_path, part_name, part_caption, self._on_bytes())
            tmp.unlink(missing_ok=True)
            if upload_path == path:
                self._unchanged(path, st)
            with self.db:
                self.db.execute("INSERT INTO parts VALUES(?, ?, ?, ?, ?)", (content, n, msg_id, length, sha))

    @staticmethod
    def _unchanged(path, st):
        try:
            now_st = path.stat()
        except FileNotFoundError:
            raise FileChanged(path) from None
        if (now_st.st_size, now_st.st_mtime_ns) != (st.st_size, st.st_mtime_ns):
            raise FileChanged(path)

    async def _file(self, snap, path_id, rel, size, mtime, old_content, worker, warnings, repairing):
        path = self.config.library / rel
        try:
            st = path.stat()
            content = await self.store(path, Path(rel).name, rel, worker=worker)
            if repairing and old_content is not None and content != old_content:
                # an old snapshot must keep the version it had, or lose the file; never a newer one
                warnings.append(f"{rel}: damaged in the channel and changed on disk since this "
                                "snapshot; that version is lost")
                with self.db:
                    self.db.execute("DELETE FROM entries WHERE snapshot = ? AND path = ?", (snap, path_id))
                return
        except (FileNotFoundError, FileChanged) as e:
            self.check_library()  # a vanished disk must not look like deleted files
            gone = isinstance(e, FileNotFoundError) or not path.exists()
            if repairing:
                warnings.append(f"{rel}: damaged in the channel and {'gone' if gone else 'changing'} "
                                "on disk; lost from this snapshot")
            else:
                warnings.append(f"{rel}: {'deleted' if gone else 'kept changing'} before it was "
                                "uploaded; left out of this snapshot")
            with self.db:
                self.db.execute("DELETE FROM entries WHERE snapshot = ? AND path = ?", (snap, path_id))
            return
        except OSError as e:
            self.check_library()
            if not isinstance(e, PermissionError):
                raise BackupError(f"cannot read {rel}: {e.strerror or e}") from e
            warnings.append(f"{rel}: {e.strerror}; left out of this snapshot")
            with self.db:
                self.db.execute("DELETE FROM entries WHERE snapshot = ? AND path = ?", (snap, path_id))
            return
        with self.db:
            self.db.execute("UPDATE entries SET content = ?, size = ?, mtime_ns = ? "
                            "WHERE snapshot = ? AND path = ?",
                            (content, st.st_size, st.st_mtime_ns, snap, path_id))
            self.db.execute("INSERT OR REPLACE INTO hashcache VALUES(?, ?, ?, ?)",
                            (path_id, st.st_size, st.st_mtime_ns, content))
        self.progress.file_done(size)

    async def publish_index(self, snap):
        count, size = self.db.execute(
            "SELECT count(*), coalesce(sum(size), 0) FROM entries WHERE snapshot = ?", (snap,)).fetchone()
        dest = self.config.state / "index.upload"
        await asyncio.to_thread(idx.export, self.db, self.key, dest)
        stamp = dt.datetime.now().astimezone()
        msg_id = await self.tg.upload(
            dest, f"index-{stamp:%Y%m%d-%H%M%S}.bin",
            f"Backup index, snapshot {snap}, {stamp:%Y-%m-%d %H:%M %Z}: {count} files, {human(size)}")
        await self.tg.pin(msg_id)
        dest.unlink()
        log.info("Index published as message %d", msg_id)

    async def run(self):
        """Upload every unfinished snapshot. Returns one result dict per snapshot."""
        results = []
        for snap, dump, dump_content in self.db.execute(
                "SELECT id, dump, dump_content FROM snapshots WHERE status IN ('uploading', 'repairing') "
                "ORDER BY id").fetchall():
            results.append(await self._run_snapshot(snap, dump, dump_content))
        return results

    async def _run_snapshot(self, snap, dump, dump_content):
        warnings = []
        started, self.new_files, self.new_bytes = time.monotonic(), 0, 0
        repairing = self.db.execute("SELECT status FROM snapshots WHERE id = ?", (snap,)).fetchone()[0] == "repairing"
        local = self.config.state / "dumps" / dump
        if dump_content is not None and not self.db.execute(
                "SELECT complete FROM contents WHERE id = ?", (dump_content,)).fetchone()[0]:
            if local.exists():
                dump_content = None  # damaged in the channel, but still here: upload it again
            else:
                warnings.append(f"the database dump {dump} is damaged in the channel and gone here; "
                                "restore this snapshot's files with a newer snapshot's dump")
        if dump_content is None:
            if not local.exists():
                raise BackupError(f"the dump of snapshot {snap} ({local}) is gone; make a new snapshot")
            content = await self.store(local, dump, encrypt=True)
            with self.db:
                self.db.execute("UPDATE snapshots SET dump_content = ? WHERE id = ?", (content, snap))
            local.unlink()
            log.info("Uploaded database dump %s", dump)
            self.new_files = self.new_bytes = 0  # count photos and videos only

        todo = self.db.execute("""
            SELECT e.path, p.path, e.size, e.mtime_ns, e.content FROM entries e JOIN paths p ON p.id = e.path
            LEFT JOIN contents c ON c.id = e.content
            WHERE e.snapshot = ? AND (e.content IS NULL OR NOT c.complete) ORDER BY p.path""", (snap,)).fetchall()
        self.progress = Progress(snap, len(todo), sum(t[2] for t in todo), self.status)
        if todo:
            log.info("Snapshot %d: %d files (%s) to check or upload", snap, len(todo), human(self.progress.size))
        queue = collections.deque(todo)
        index_due = [time.monotonic() + INDEX_EVERY]

        async def work(worker):
            while queue:
                await self.wait_while_paused()
                await self._file(snap, *queue.popleft(), worker, warnings, repairing)
                if time.monotonic() > index_due[0]:
                    index_due[0] = time.monotonic() + INDEX_EVERY
                    await self.publish_index(snap)

        try:
            async with asyncio.TaskGroup() as group:  # one failure cancels the other workers
                for worker in self.workers[:max(1, len(todo))]:
                    group.create_task(work(worker))
        except ExceptionGroup as e:
            raise e.exceptions[0] from None

        with self.db:
            self.db.execute("UPDATE snapshots SET status = 'complete', completed = ?, warnings = ? "
                            "WHERE id = ?", (now(), "\n".join(warnings), snap))
        await self.publish_index(snap)
        for w in warnings:
            log.warning(w)
        count, total = self.db.execute(
            "SELECT count(*), coalesce(sum(size), 0) FROM entries WHERE snapshot = ?", (snap,)).fetchone()
        log.info("Snapshot %d complete: %d files, %s%s", snap, count, human(total),
                 f", {len(warnings)} warnings" if warnings else "")
        return {"snapshot": snap, "files": count, "bytes": total, "new_files": self.new_files,
                "new_bytes": self.new_bytes, "seconds": int(time.monotonic() - started),
                "warnings": warnings}
