#!/usr/bin/env python3
"""Encrypted, incremental Immich backups stored in a private Telegram channel.

Files are split into chunks, encrypted, and bundled into large "packs"; each pack
is one Telegram message. A SQLite index maps files to chunks. The index is itself
encrypted, uploaded and pinned, so the channel + passphrase are enough to restore.
"""
import argparse
import asyncio
import contextlib
import datetime as dt
import fcntl
import gzip
import hashlib
import json
import logging
import os
import random
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

log = logging.getLogger("tgbackup")

CHUNK = 8 * 1024 * 1024
INDEX_MAGIC = b"IMTGIDX1"
INDEX_EVERY = 3600  # during long runs, also publish the index this often (seconds)

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value BLOB);
CREATE TABLE IF NOT EXISTS packs(id INTEGER PRIMARY KEY, msg_id INTEGER, size INTEGER);
-- chunks: JSON list of [pack id, offset, length], one per CHUNK bytes of plaintext
CREATE TABLE IF NOT EXISTS blobs(sha TEXT PRIMARY KEY, size INTEGER, chunks TEXT);
CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, size INTEGER, mtime_ns INTEGER, sha TEXT);
-- every uploaded chunk by its plaintext SHA-256: lets an interrupted large file resume
CREATE TABLE IF NOT EXISTS chunks(sha TEXT PRIMARY KEY, pack INTEGER, offset INTEGER, length INTEGER);
"""


class BackupError(Exception):
    pass


# ---------------------------------------------------------------- encryption

class Crypto:
    def __init__(self, passphrase, salt):
        self.salt = salt
        self.aes = AESGCM(hashlib.scrypt(
            passphrase.encode(), salt=salt, n=2**17, r=8, p=1, maxmem=256 * 2**20, dklen=32))

    def encrypt(self, data):
        nonce = os.urandom(12)
        return nonce + self.aes.encrypt(nonce, data, None)

    def decrypt(self, data):
        return self.aes.decrypt(data[:12], data[12:], None)


# ---------------------------------------------------------------- Telegram

def parse_proxy(url):
    """TG_PROXY such as socks5h://user:pass@127.0.0.1:10808 -> Telethon's proxy dict."""
    if not url:
        return None
    from urllib.parse import unquote, urlsplit
    u = urlsplit(url)
    kinds = {"socks5": "socks5", "socks5h": "socks5", "socks4": "socks4", "socks4a": "socks4",
             "http": "http"}
    try:
        port = u.port
    except ValueError:
        port = None
    if u.scheme not in kinds or not u.hostname or not port:
        raise BackupError(f"TG_PROXY must look like socks5h://127.0.0.1:1080, not {url!r}")
    proxy = {"proxy_type": kinds[u.scheme], "addr": u.hostname, "port": port, "rdns": True}
    if u.username:
        proxy["username"] = unquote(u.username)
        proxy["password"] = unquote(u.password or "")
    return proxy


class Telegram:
    """Each operation opens its own connection, so nothing idles during hashing."""

    def __init__(self, state):
        self.api_id = int(env("TG_API_ID"))
        self.api_hash = env("TG_API_HASH")
        self.token = env("TG_BOT_TOKEN")
        self.chat = int(env("TG_CHAT_ID"))
        self.proxy = parse_proxy(os.environ.get("TG_PROXY", ""))
        self.channel_file = state / "channel.json"
        self.session_file = state / "telegram.session"
        self.session = self.session_file.read_text() if self.session_file.exists() else ""

    def _call(self, operation):
        from telethon import errors
        for attempt in range(6):
            try:
                return asyncio.run(self._connected(operation))
            except (OSError, asyncio.TimeoutError, errors.ServerError) as e:
                if attempt == 5:
                    raise
                delay = 15 * 2**attempt
                log.warning("Telegram: %s; retrying in %ds", e or type(e).__name__, delay)
                time.sleep(delay)

    async def _connected(self, operation):
        from telethon import TelegramClient
        from telethon.sessions import StringSession
        client = TelegramClient(StringSession(self.session), self.api_id, self.api_hash,
                                flood_sleep_threshold=24 * 3600, proxy=self.proxy)
        await client.start(bot_token=self.token)
        try:
            if not self.session:
                self.session = client.session.save()
                self.session_file.touch(mode=0o600)
                self.session_file.write_text(self.session)
            return await operation(client, await self._channel(client))
        finally:
            await client.disconnect()

    async def _channel(self, client, wait=600):
        """The channel as an input peer. Telegram tells a bot a private channel's access hash
        only in an update from that channel, so on a new machine wait for a post there."""
        from telethon import events, utils
        from telethon.tl.types import InputPeerChannel
        channel_id, _ = utils.resolve_id(self.chat)
        if self.channel_file.exists():
            saved = json.loads(self.channel_file.read_text())
            if saved.get("id") == channel_id:
                return InputPeerChannel(channel_id, saved["access_hash"])
        try:
            peer = await client.get_input_entity(self.chat)
        except ValueError:
            seen = asyncio.get_running_loop().create_future()

            async def on_update(update):
                if seen.done():
                    return
                try:
                    seen.set_result(await client.get_input_entity(self.chat))
                except ValueError:
                    pass

            client.add_event_handler(on_update, events.Raw)
            log.warning("The bot does not know channel %s yet. Post any message in it now "
                        "(waiting %d minutes).", self.chat, wait // 60)
            try:
                peer = await asyncio.wait_for(seen, wait)
            except asyncio.TimeoutError:
                raise BackupError("no post from the channel arrived: check TG_CHAT_ID and that "
                                  "the bot is an administrator there") from None
            finally:
                client.remove_event_handler(on_update)
            log.info("Channel found; remembered in %s", self.channel_file)
        self.channel_file.touch(mode=0o600)
        self.channel_file.write_text(json.dumps({"id": channel_id, "access_hash": peer.access_hash}))
        return peer

    def upload(self, path, name, caption=""):
        from telethon.tl.types import DocumentAttributeFilename

        async def op(client, chat):
            msg = await client.send_file(
                chat, str(path), caption=caption, force_document=True, silent=True,
                attributes=[DocumentAttributeFilename(name)])
            return msg.id
        return self._call(op)

    def download(self, msg_id, path):
        async def op(client, chat):
            msg = await client.get_messages(chat, ids=msg_id)
            if not msg or not msg.file:
                raise BackupError(f"Telegram message {msg_id} is missing or has no file")
            await client.download_media(msg, file=str(path))
        self._call(op)

    def sizes(self, msg_ids):
        """{message id: file size} for the messages that still exist."""
        async def op(client, chat):
            found = {}
            for i in range(0, len(msg_ids), 100):
                for msg in await client.get_messages(chat, ids=msg_ids[i:i + 100]):
                    if msg and msg.file:
                        found[msg.id] = msg.file.size
            return found
        return self._call(op)

    def pinned(self):
        from telethon.tl.functions.channels import GetFullChannelRequest

        async def op(client, chat):
            return (await client(GetFullChannelRequest(chat))).full_chat.pinned_msg_id
        return self._call(op)

    def pin(self, msg_id):
        async def op(client, chat):
            await client.pin_message(chat, msg_id, notify=False)
        self._call(op)

    def delete(self, msg_id):
        async def op(client, chat):
            await client.delete_messages(chat, msg_id)
        self._call(op)

    def notify(self, text):
        async def op(client, chat):
            await client.send_message(chat, text)
        self._call(op)


# ---------------------------------------------------------------- index

def open_db(path):
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    return db


def publish_index(db, crypto, remote, state):
    snapshot = state / "index.tmp"
    snapshot.unlink(missing_ok=True)
    db.execute("VACUUM INTO ?", (str(snapshot),))
    blob = INDEX_MAGIC + crypto.salt + crypto.encrypt(gzip.compress(snapshot.read_bytes()))
    snapshot.write_bytes(blob)
    count, size = db.execute("SELECT count(*), coalesce(sum(size), 0) FROM files").fetchone()
    now = dt.datetime.now().astimezone()
    msg_id = remote.upload(snapshot, f"index-{now:%Y%m%d-%H%M%S}.bin",
                           f"Backup index {now:%Y-%m-%d %H:%M %Z}: {count} files, {human(size)}")
    remote.pin(msg_id)
    snapshot.unlink()
    log.info("Index published as message %d", msg_id)
    return msg_id


def fetch_index(remote, passphrase, dest, msg_id):
    """Download and decrypt an index into dest. Returns the matching Crypto."""
    raw = dest.with_suffix(".download")
    raw.unlink(missing_ok=True)
    try:
        remote.download(msg_id, raw)
        data = raw.read_bytes()
    finally:
        raw.unlink(missing_ok=True)
    if not data.startswith(INDEX_MAGIC):
        raise BackupError(f"message {msg_id} is not a backup index; pin the newest index-*.bin "
                          "message in the channel (or pass --index when restoring)")
    n = len(INDEX_MAGIC)
    crypto = Crypto(passphrase, data[n:n + 16])
    try:
        plain = gzip.decompress(crypto.decrypt(data[n + 16:]))
    except InvalidTag:
        raise BackupError("cannot decrypt the index: wrong BACKUP_PASSPHRASE?") from None
    tmp = dest.with_suffix(".new")
    tmp.write_bytes(plain)
    os.replace(tmp, dest)
    return crypto


def open_state(remote, state, passphrase):
    """Open local state, recovering it from Telegram if this is a fresh machine."""
    path = state / "index.db"
    if not path.exists():
        msg_id = remote.pinned()
        if msg_id:
            log.info("No local state; recovering it from pinned message %d", msg_id)
            fetch_index(remote, passphrase, path, msg_id)
        else:
            log.info("No local state and nothing pinned: starting a new backup")
    db = open_db(path)
    meta = dict(db.execute("SELECT key, value FROM meta"))
    if "salt" not in meta:
        crypto = Crypto(passphrase, os.urandom(16))
        with db:
            db.executemany("INSERT INTO meta VALUES(?, ?)",
                           [("salt", crypto.salt), ("check", crypto.encrypt(b"ok"))])
        return db, crypto
    crypto = Crypto(passphrase, meta["salt"])
    try:
        crypto.decrypt(meta["check"])
    except InvalidTag:
        raise BackupError("BACKUP_PASSPHRASE differs from the one this backup was created with") from None
    return db, crypto


# ---------------------------------------------------------------- backup

class Packer:
    """Accumulates encrypted chunks and commits files once their packs are uploaded.
    Each uploaded chunk is recorded, so a run cut off in the middle of a large file
    resumes after its last uploaded pack instead of starting the file again."""

    def __init__(self, db, crypto, remote, state, pack_size):
        self.db, self.crypto, self.remote = db, crypto, remote
        self.path, self.pack_size = state / "pack.tmp", pack_size
        self.pending = {}  # sha -> (size, chunks), fully packed but maybe not uploaded
        self.files = []    # (path, size, mtime_ns, sha) waiting on pending
        self.current = {}  # chunk sha -> ref, for chunks in the pack being built
        self.uploaded = 0
        self.progress = ""
        self.next_id = db.execute("SELECT coalesce(max(id), 0) + 1 FROM packs").fetchone()[0]
        self.out = open(self.path, "wb")

    def add_chunk(self, data):
        sha = hashlib.sha256(data).hexdigest()
        if sha in self.current:
            return self.current[sha]
        row = self.db.execute("SELECT pack, offset, length FROM chunks WHERE sha = ?", (sha,)).fetchone()
        if row:
            return list(row)
        data = self.crypto.encrypt(data)
        if self.out.tell() and self.out.tell() + len(data) > self.pack_size:
            self.flush()
        ref = [self.next_id, self.out.tell(), len(data)]
        self.out.write(data)
        self.current[sha] = ref
        return ref

    def flush(self):
        size = self.out.tell()
        self.out.close()
        if size:
            msg_id = self.remote.upload(self.path, f"pack-{self.next_id:06d}.bin")
            log.info("Uploaded pack %d (%s)%s", self.next_id, human(size), self.progress)
        with self.db:
            if size:
                self.db.execute("INSERT INTO packs VALUES(?, ?, ?)", (self.next_id, msg_id, size))
                self.db.executemany("INSERT OR IGNORE INTO chunks VALUES(?, ?, ?, ?)",
                                    [(s, *ref) for s, ref in self.current.items()])
                self.next_id += 1
                self.uploaded += size
            self.db.executemany("INSERT OR IGNORE INTO blobs VALUES(?, ?, ?)",
                                [(s, n, json.dumps(c)) for s, (n, c) in self.pending.items()])
            self.db.executemany("INSERT OR REPLACE INTO files VALUES(?, ?, ?, ?)", self.files)
        self.pending, self.files, self.current = {}, [], {}
        self.out = open(self.path, "wb")

    def close(self):
        self.out.close()
        self.path.unlink(missing_ok=True)


def scan(source, dirs):
    def fail(error):
        raise error  # an unreadable folder must not look like deleted files

    for name in dirs:
        if not (source / name).is_dir():
            log.warning("Folder %s does not exist, skipping", source / name)
            continue
        for folder, _, names in os.walk(source / name, onerror=fail):
            for n in names:
                path = Path(folder, n)
                if n.endswith(".tmp") or path.is_symlink() or not path.is_file():
                    continue
                yield path


def hash_file(path):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def store_file(path, sha, packer):
    """Pack one file. Returns False if it changed since it was hashed."""
    digest, size, chunks = hashlib.sha256(), 0, []
    with open(path, "rb") as f:
        while data := f.read(CHUNK):
            digest.update(data)
            size += len(data)
            chunks.append(packer.add_chunk(data))
    if digest.hexdigest() != sha:
        return False
    packer.pending[sha] = (size, chunks)
    return True


def check_db_dump(source, paths):
    """Immich dumps its database at night only if it is running, so check for a recent one."""
    dumps = [p.stat().st_mtime for p in (source / "backups").glob("*.sql.gz")]
    if not dumps:
        return "No Immich database dump found in backups/. Photos alone cannot restore albums, users or faces."
    newest = 0
    for p in paths:
        if p.name != ".immich" and p.relative_to(source).parts[0] != "backups":
            with contextlib.suppress(FileNotFoundError):
                newest = max(newest, p.stat().st_ctime)  # mtime can be the photo's own date
    if newest > max(dumps) + 600:
        return ("Files were added or changed after the newest database dump. "
                "Start Immich and run immich-backup again to include a fresh one.")


def run_backup(remote, source, state, passphrase, dirs, pack_size):
    started = last_index = time.time()
    paths = sorted(scan(source, dirs))
    # Immich puts .immich marker files in its folders; they do not count as content.
    if not any(p.name != ".immich" for p in paths):
        raise BackupError(f"no files found under {source}; is UPLOAD_LOCATION mounted?")
    db, crypto = open_state(remote, state, passphrase)
    known = {p: (s, m) for p, s, m in db.execute("SELECT path, size, mtime_ns FROM files")}
    changes_before = db.total_changes
    problems = []
    if warning := check_db_dump(source, paths):
        problems.append(warning)
    packer = Packer(db, crypto, remote, state, pack_size)
    todo = {}  # path -> size, for the files this run has to read
    for path in paths:
        with contextlib.suppress(OSError):
            st = path.stat()
            if known.get(str(path.relative_to(source))) != (st.st_size, st.st_mtime_ns):
                todo[path] = st.st_size
    total, done, left = sum(todo.values()), 0, len(todo)
    log.info("%d files, %d of them new or changed (%s)", len(paths), len(todo), human(total))
    seen, new = set(), 0
    try:
        for path in paths:
            rel = str(path.relative_to(source))
            if path in todo:
                packer.progress = f"; {human(done)} of {human(total)} read, {left} files left"
                done, left = done + todo[path], left - 1
            try:
                rel.encode()
                st = path.stat()
                seen.add(rel)
                if known.get(rel) == (st.st_size, st.st_mtime_ns):
                    continue
                sha = hash_file(path)
                have = sha in packer.pending or db.execute(
                    "SELECT 1 FROM blobs WHERE sha = ?", (sha,)).fetchone()
                if not have and not store_file(path, sha, packer):
                    log.warning("%s changed while being read; will retry next run", rel)
                    continue
            except FileNotFoundError:
                seen.discard(rel)  # deleted or moved since the scan
                continue
            except (PermissionError, UnicodeEncodeError) as e:
                problems.append(f"Skipped {rel!r}: {e}")
                continue
            packer.files.append((rel, st.st_size, st.st_mtime_ns, sha))
            new += 1
            if time.time() - last_index > INDEX_EVERY:
                packer.flush()
                publish_index(db, crypto, remote, state)
                last_index = time.time()
        packer.flush()
    finally:
        packer.close()
    gone = known.keys() - seen
    with db:
        db.executemany("DELETE FROM files WHERE path = ?", [(p,) for p in gone])
    # "published" is only set after a successful publish, so a failed one is retried.
    pub = db.execute("SELECT value FROM meta WHERE key = 'published'").fetchone()
    if db.total_changes != changes_before or not pub or pub[0] != 1:
        with db:
            db.execute("INSERT OR REPLACE INTO meta VALUES('published', 0)")
        publish_index(db, crypto, remote, state)
        with db:
            db.execute("INSERT OR REPLACE INTO meta VALUES('published', 1)")
    db.close()
    log.info("Done in %ds: %d new/changed, %d removed, %s uploaded",
             time.time() - started, new, len(gone), human(packer.uploaded))
    return problems


# ---------------------------------------------------------------- restore / verify

def restore(remote, target, passphrase, prefix="", msg_id=None):
    target.mkdir(parents=True, exist_ok=True)
    msg_id = msg_id or remote.pinned()
    if not msg_id:
        raise BackupError("no pinned index in the channel; pass --index MESSAGE_ID")
    work = Path(tempfile.mkdtemp(prefix=".tgrestore-", dir=target))
    errors = []
    try:
        crypto = fetch_index(remote, passphrase, work / "index.db", msg_id)
        db = open_db(work / "index.db")
        packs = dict(db.execute("SELECT id, msg_id FROM packs"))
        wanted = {}  # sha -> [(path, mtime_ns)]
        for rel, mtime, sha in db.execute("SELECT path, mtime_ns, sha FROM files ORDER BY path"):
            if not rel.startswith(prefix):
                continue
            dest = target / rel
            if dest.exists():
                if hash_file(dest) != sha:
                    errors.append(f"{rel}: a different file already exists, left untouched")
                continue
            wanted.setdefault(sha, []).append((dest, mtime))
        by_pack, remaining = {}, {}
        for sha in wanted:
            chunks = json.loads(db.execute("SELECT chunks FROM blobs WHERE sha = ?", (sha,)).fetchone()[0])
            remaining[sha] = len(chunks)
            for i, (pack, offset, length) in enumerate(chunks):
                by_pack.setdefault(pack, []).append((offset, length, sha, i))
        db.close()

        def finish(sha):
            part = work / sha
            part.touch()
            if hash_file(part) != sha:
                errors.append(f"{wanted[sha][0][0]}: checksum mismatch")
            else:
                for dest, mtime in wanted[sha]:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    tmp = work / "placing"
                    shutil.copyfile(part, tmp) if len(wanted[sha]) > 1 else os.replace(part, tmp)
                    os.utime(tmp, ns=(mtime, mtime))
                    os.replace(tmp, dest)
            part.unlink(missing_ok=True)

        log.info("Restoring %d files from %d packs", sum(map(len, wanted.values())), len(by_pack))
        for sha in [s for s, n in remaining.items() if n == 0]:
            finish(sha)
        for n, pack in enumerate(sorted(by_pack), 1):
            log.info("Pack %d of %d", n, len(by_pack))
            local = work / "pack"
            try:
                remote.download(packs[pack], local)
                with open(local, "rb") as f:
                    for offset, length, sha, i in sorted(by_pack[pack]):
                        f.seek(offset)
                        data = crypto.decrypt(f.read(length))
                        with open(work / sha, "r+b" if (work / sha).exists() else "wb") as out:
                            out.seek(i * CHUNK)
                            out.write(data)
                        remaining[sha] -= 1
                        if remaining[sha] == 0:
                            finish(sha)
            except (BackupError, InvalidTag) as e:
                # Lose what is in this pack, keep restoring the rest.
                errors.append(f"pack {pack}: {e or 'corrupt data'}")
            local.unlink(missing_ok=True)
        for sha, n in remaining.items():
            if n:
                errors += [f"{dest.relative_to(target)}: not restored" for dest, _ in wanted[sha]]
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return errors


def verify(remote, state, passphrase, repair=False):
    """Check every pack still exists, and fully decrypt one random pack."""
    db, crypto = open_state(remote, state, passphrase)
    packs = db.execute("SELECT id, msg_id, size FROM packs").fetchall()
    if not packs:
        raise BackupError("nothing has been backed up yet")
    sizes = remote.sizes([m for _, m, _ in packs])
    bad = {p for p, m, size in packs if sizes.get(m) != size}
    blobs = [(sha, json.loads(c)) for sha, c in db.execute("SELECT sha, chunks FROM blobs")]
    healthy = [(p, m) for p, m, _ in packs if p not in bad]
    if healthy:
        pack, msg_id = random.choice(healthy)
        local = state / "verify.tmp"
        try:
            remote.download(msg_id, local)
            with open(local, "rb") as f:
                for _, chunks in blobs:
                    for p, offset, length in chunks:
                        if p == pack:
                            f.seek(offset)
                            crypto.decrypt(f.read(length))
        except InvalidTag:
            bad.add(pack)
        finally:
            local.unlink(missing_ok=True)
        log.info("Test-decrypted pack %d", pack)
    lost = [sha for sha, chunks in blobs if any(p in bad for p, _, _ in chunks)]
    log.info("%d packs checked, %d missing or damaged, %d files affected", len(packs), len(bad), len(lost))
    if bad and repair:
        with db:
            db.executemany("DELETE FROM packs WHERE id = ?", [(p,) for p in bad])
            db.executemany("DELETE FROM blobs WHERE sha = ?", [(s,) for s in lost])
            db.executemany("DELETE FROM chunks WHERE pack = ?", [(p,) for p in bad])
            db.executemany("DELETE FROM files WHERE sha = ?", [(s,) for s in lost])
        log.info("Forgot the damaged packs; the next run re-uploads those files from disk")
    db.close()
    return not bad


def check(remote, state):
    """Prove that the bot can upload, download, pin and delete in the channel."""
    a, b = state / "check.up", state / "check.down"
    a.write_bytes(os.urandom(1024 * 1024))
    try:
        msg_id = remote.upload(a, "check.bin", "Connection check")
        try:
            remote.download(msg_id, b)
            if a.read_bytes() != b.read_bytes():
                raise BackupError("downloaded data differs from the upload")
            remote.pin(msg_id)
            if remote.pinned() != msg_id:
                raise BackupError("pinning did not work; give the bot the 'Edit messages' right")
        finally:
            remote.delete(msg_id)
    finally:
        a.unlink(missing_ok=True)
        b.unlink(missing_ok=True)


# ---------------------------------------------------------------- command line

def env(name, default=None):
    value = os.environ.get(name) or default
    if value is None:
        raise BackupError(f"{name} is not set")
    return value


def human(n):
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024:
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024
    return f"{n:.1f} TiB"


@contextlib.contextmanager
def locked(state):
    with open(state / "lock", "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BackupError("another backup or verify is already running") from None
        yield


def backup_and_report(remote, state):
    """Run once; send problems to the channel. Returns True if all went well."""
    try:
        pack_size = int(env("PACK_SIZE_MB", "512")) * 1024 * 1024
        if not 16 * 2**20 <= pack_size <= 1900 * 2**20:
            raise BackupError("PACK_SIZE_MB must be between 16 and 1900")
        with locked(state):
            problems = run_backup(
                remote, Path(env("SOURCE", "/source")), state, env("BACKUP_PASSPHRASE"),
                env("BACKUP_DIRS", "library,upload,profile,backups").split(","), pack_size)
        title = "Immich backup finished with warnings"
    except Exception as e:
        log.exception("Backup failed")
        problems, title = [f"{type(e).__name__}: {e}"], "Immich backup FAILED"
    if problems:
        for p in problems:
            log.warning(p)
        more = f"\n… and {len(problems) - 10} more, see the container log" if len(problems) > 10 else ""
        try:
            remote.notify((title + "\n" + "\n".join(problems[:10]))[:3900] + more)
        except Exception:
            log.exception("Could not send the notification")
    return not problems


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("telethon").setLevel(logging.WARNING)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="test the Telegram setup with a 1 MB round trip")
    sub.add_parser("run", help="back up once")
    v = sub.add_parser("verify", help="check that everything is still in the channel")
    v.add_argument("--repair", action="store_true", help="re-upload lost files on the next run")
    r = sub.add_parser("restore", help="restore files into a folder")
    r.add_argument("target", type=Path)
    r.add_argument("--path", default="", help="only paths starting with this, e.g. upload/<user id>/")
    r.add_argument("--index", type=int, help="message ID of an older index")
    args = ap.parse_args()

    state = Path(os.environ.get("STATE", "/state"))
    state.mkdir(parents=True, exist_ok=True)
    try:
        remote = Telegram(state)
        passphrase = env("BACKUP_PASSPHRASE")
        if args.cmd == "check":
            check(remote, state)
            log.info("Telegram setup works: upload, download, pin and delete all succeeded")
        elif args.cmd == "run":
            return 0 if backup_and_report(remote, state) else 1
        elif args.cmd == "verify":
            with locked(state):
                return 0 if verify(remote, state, passphrase, args.repair) else 1
        elif args.cmd == "restore":
            errors = restore(remote, args.target, passphrase, args.path, args.index)
            for e in errors:
                log.error(e)
            log.info("Restore finished with %d problems", len(errors))
            return 1 if errors else 0
    except BackupError as e:
        log.error("%s", e)
        return 1


if __name__ == "__main__":
    sys.exit(main())
