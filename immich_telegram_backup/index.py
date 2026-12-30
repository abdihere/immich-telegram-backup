"""The index: a SQLite database of stored contents and snapshots.

It is uploaded, encrypted, after every snapshot and pinned in the channel, so a new machine can
recover it with the passphrase alone.
"""
import gzip
import io
import logging
import os
import sqlite3

from . import BackupError
from .crypto import Key, decrypt_stream, encrypt_stream

log = logging.getLogger(__name__)

INDEX_MAGIC = b"IMTGIDX2"
VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value);
-- one row per distinct file content
CREATE TABLE IF NOT EXISTS contents(
    id INTEGER PRIMARY KEY, sha256 TEXT UNIQUE NOT NULL, sha1 TEXT NOT NULL, size INTEGER NOT NULL,
    encrypted INTEGER NOT NULL, complete INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS contents_sha1 ON contents(sha1);
-- a content is stored as one or more messages, each holding PART_SIZE bytes of plaintext
CREATE TABLE IF NOT EXISTS parts(
    content INTEGER NOT NULL REFERENCES contents, n INTEGER NOT NULL, msg_id INTEGER NOT NULL,
    size INTEGER NOT NULL, sha256 TEXT NOT NULL, PRIMARY KEY(content, n));
CREATE TABLE IF NOT EXISTS paths(id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL);
-- status: uploading, complete, repairing (verify found damage). flagged: why the mass-deletion
-- guard stopped pruning, until confirmed. AUTOINCREMENT: IDs are never reused.
CREATE TABLE IF NOT EXISTS snapshots(
    id INTEGER PRIMARY KEY AUTOINCREMENT, created TEXT NOT NULL, status TEXT NOT NULL, dump TEXT NOT NULL,
    dump_content INTEGER REFERENCES contents, completed TEXT, warnings TEXT NOT NULL DEFAULT '',
    flagged TEXT NOT NULL DEFAULT '');
-- the manifest; content is NULL until the file has been hashed
CREATE TABLE IF NOT EXISTS entries(
    snapshot INTEGER NOT NULL REFERENCES snapshots, path INTEGER NOT NULL REFERENCES paths,
    size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, content INTEGER REFERENCES contents,
    PRIMARY KEY(snapshot, path));
-- messages to delete from the channel (prune forgets them first, then deletes)
CREATE TABLE IF NOT EXISTS trash(msg_id INTEGER PRIMARY KEY);
-- what each path held when it was last hashed, to skip hashing unchanged files
CREATE TABLE IF NOT EXISTS hashcache(
    path INTEGER PRIMARY KEY REFERENCES paths, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
    content INTEGER NOT NULL REFERENCES contents);
"""


def connect(path):
    db = sqlite3.connect(path, check_same_thread=False)  # one task at a time, maybe in a worker thread
    db.executescript(SCHEMA)
    columns = {row[1] for row in db.execute("PRAGMA table_info(snapshots)")}
    if "flagged" not in columns:  # indexes made before the mass-deletion guard
        with db:
            db.execute("ALTER TABLE snapshots ADD COLUMN flagged TEXT NOT NULL DEFAULT ''")
    return db


def setup(db, passphrase, mode):
    """Check the passphrase and mode against the index, or initialise a new one.
    Returns (Key, mode)."""
    meta = dict(db.execute("SELECT key, value FROM meta"))
    if "salt" not in meta:
        key = Key(passphrase, os.urandom(16))
        mode = mode or "encrypted"
        with db:
            db.executemany("INSERT INTO meta VALUES(?, ?)", [
                ("version", VERSION), ("salt", key.salt), ("check", key.seal(b"ok")), ("mode", mode)])
        log.info("New backup in %s mode", mode)
        return key, mode
    if meta.get("version") != VERSION:
        raise BackupError(f"this index has format version {meta.get('version')}; "
                          f"this program reads version {VERSION}")
    key = Key(passphrase, meta["salt"])
    try:
        key.open(meta["check"])
    except BackupError:
        raise BackupError("BACKUP_PASSPHRASE differs from the one this backup was created with") from None
    if mode and mode != meta["mode"]:
        raise BackupError(f"this backup is in {meta['mode']} mode; changing BACKUP_MODE needs a new "
                          "channel (or a new index), since everything would be uploaded again")
    return key, meta["mode"]


def path_id(db, path):
    row = db.execute("SELECT id FROM paths WHERE path = ?", (path,)).fetchone()
    return row[0] if row else db.execute("INSERT INTO paths(path) VALUES(?)", (path,)).lastrowid


def export(db, key, dest):
    """Write an encrypted copy of the index to dest."""
    plain = dest.with_suffix(".plain")
    plain.unlink(missing_ok=True)
    db.execute("VACUUM INTO ?", (str(plain),))
    try:
        data = gzip.compress(plain.read_bytes(), 6)
    finally:
        plain.unlink()
    with open(dest, "wb") as out:
        out.write(INDEX_MAGIC + key.salt)
        encrypt_stream(key, io.BytesIO(data), out, len(data))


def import_(src, passphrase, dest):
    """Decrypt an uploaded index from src into dest."""
    with open(src, "rb") as f:
        head = f.read(len(INDEX_MAGIC) + 16)
        if head[:len(INDEX_MAGIC)] != INDEX_MAGIC:
            raise BackupError("that message is not a backup index (pin the newest index-*.bin "
                              "message, or pass --index)")
        key = Key(passphrase, head[len(INDEX_MAGIC):])
        buf = io.BytesIO()
        try:
            decrypt_stream(key, f, buf)
        except BackupError:
            raise BackupError("cannot decrypt the index: wrong BACKUP_PASSPHRASE?") from None
    tmp = dest.with_suffix(".new")
    tmp.write_bytes(gzip.decompress(buf.getvalue()))
    os.replace(tmp, dest)
