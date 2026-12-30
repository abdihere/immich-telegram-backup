"""Verify the channel, apply the retention policy (prune), and confirm flagged snapshots."""
import asyncio
import datetime as dt
import hashlib
import logging
import random

from . import BackupError
from .backup import human
from .crypto import decrypt_stream, encrypted_size

log = logging.getLogger(__name__)


# ------------------------------------------------------------------ verify

async def verify(config, db, key, tg, sample_bytes):
    """Check that every stored message exists with the right size, and download and check a
    random sample. Damaged contents are forgotten and their snapshots marked for repair, so the
    next upload sends those files again from disk. Returns a report."""
    parts = db.execute("""SELECT p.content, p.n, p.msg_id, p.size, p.sha256, c.encrypted
        FROM parts p JOIN contents c ON c.id = p.content WHERE c.complete""").fetchall()
    if not parts:
        raise BackupError("nothing has been uploaded yet")
    expected = {msg: encrypted_size(size) if enc else size for _, _, msg, size, _, enc in parts}
    log.info("Checking %d messages in the channel", len(expected))
    sizes = await tg.sizes(list(expected))
    missing = {m for m, size in expected.items() if sizes.get(m) is None}
    damaged = {m for m, size in expected.items() if m not in missing and sizes[m] != size}

    healthy = [p for p in parts if p[2] not in missing | damaged]
    random.shuffle(healthy)
    sampled = sampled_bytes = 0
    tmp = config.state / "verify.tmp"
    for content, n, msg, size, sha, enc in healthy:
        if sampled and sampled_bytes + size > sample_bytes:
            break
        try:
            await tg.download(msg, tmp)

            def check():
                digest = hashlib.sha256()

                class Hasher:
                    def write(self, data):
                        digest.update(data)
                with open(tmp, "rb") as f:
                    if enc:
                        decrypt_stream(key, f, Hasher())
                    else:
                        while data := f.read(1024 * 1024):
                            digest.update(data)
                return digest.hexdigest()
            if await asyncio.to_thread(check) != sha:
                damaged.add(msg)
        except BackupError:
            damaged.add(msg)
        finally:
            tmp.unlink(missing_ok=True)
        sampled += 1
        sampled_bytes += size

    bad = missing | damaged
    contents = {c for c, _, msg, *_ in parts if msg in bad}
    snapshots = []
    if contents:
        marks = ",".join("?" * len(contents))
        snapshots = [s for s, in db.execute(f"""SELECT DISTINCT s.id FROM snapshots s
            LEFT JOIN entries e ON e.snapshot = s.id
            WHERE e.content IN ({marks}) OR s.dump_content IN ({marks}) ORDER BY s.id""",
            (*contents, *contents))]
        with db:
            db.executemany("DELETE FROM parts WHERE msg_id = ?", [(m,) for m in bad])
            db.executemany("UPDATE contents SET complete = 0 WHERE id = ?", [(c,) for c in contents])
            db.executemany("UPDATE snapshots SET status = 'repairing' WHERE id = ? AND status = 'complete'",
                           [(s,) for s in snapshots])
    # before the first snapshot is complete, an index may not have been published yet
    pinned = await tg.pinned() or not db.execute(
        "SELECT 1 FROM snapshots WHERE status = 'complete'").fetchone()
    report = {"messages": len(expected), "missing": len(missing), "damaged": len(damaged),
              "sampled": sampled, "sampled_bytes": sampled_bytes, "contents": len(contents),
              "snapshots": snapshots, "pinned": bool(pinned)}
    log.info("Verify: %d messages, %d missing, %d damaged; downloaded and checked %d (%s)",
             len(expected), len(missing), len(damaged), sampled, human(sampled_bytes))
    return report


def describe_verify(r):
    text = (f"{r['messages']:,} messages checked, {r['sampled']} downloaded and decrypted "
            f"({human(r['sampled_bytes'])}).")
    if r["missing"] or r["damaged"]:
        text += (f"\n{r['missing']} missing and {r['damaged']} damaged messages hold "
                 f"{r['contents']} files of snapshots {', '.join(map(str, r['snapshots']))}. "
                 "The next upload sends those files again, if they are still on disk unchanged.")
    if not r["pinned"]:
        text += "\nNo index is pinned in the channel: a new machine could not find the backup."
    return text


# ------------------------------------------------------------------ retention

def keep_policy(config):
    return {"last": config.keep_last, "daily": config.keep_daily, "weekly": config.keep_weekly,
            "monthly": config.keep_monthly, "yearly": config.keep_yearly}


def plan(db, policy):
    """(kept snapshot IDs, removed snapshot IDs) for the complete snapshots. With no policy,
    everything is kept. Unfinished snapshots are never touched; the newest is always kept."""
    complete = [(s, dt.datetime.fromisoformat(c)) for s, c in db.execute(
        "SELECT id, created FROM snapshots WHERE status = 'complete' ORDER BY id DESC")]
    if not any(policy.values()) or not complete:
        return sorted(s for s, _ in complete), []
    keep = {complete[0][0]} | {s for s, _ in complete[:policy["last"]]}
    buckets = {"daily": lambda d: d.date(), "weekly": lambda d: d.isocalendar()[:2],
               "monthly": lambda d: (d.year, d.month), "yearly": lambda d: d.year}
    for kind, bucket in buckets.items():
        seen = {}
        for s, created in complete:  # newest first: the newest of each period is kept
            b = bucket(created)
            if b not in seen and len(seen) < policy[kind]:
                seen[b] = s
        keep |= set(seen.values())
    return sorted(keep), sorted(s for s, _ in complete if s not in keep)


def orphans(db):
    """Contents no snapshot refers to, with their message IDs."""
    rows = db.execute("""SELECT c.id, c.size FROM contents c
        WHERE c.id NOT IN (SELECT content FROM entries WHERE content IS NOT NULL)
          AND c.id NOT IN (SELECT dump_content FROM snapshots WHERE dump_content IS NOT NULL)""").fetchall()
    msgs = [m for cid, _ in rows for m, in db.execute("SELECT msg_id FROM parts WHERE content = ?", (cid,))]
    return [cid for cid, _ in rows], sum(size for _, size in rows), msgs


def flagged(db):
    return db.execute("SELECT id, flagged FROM snapshots WHERE flagged != '' ORDER BY id").fetchall()


def preview(db, policy):
    keep, remove = plan(db, policy)
    if remove:
        marks = ",".join("?" * len(remove))
        # what would be orphaned: files and dumps referenced only by removed snapshots
        rows = db.execute(f"""SELECT count(*), coalesce(sum(size), 0) FROM contents c
            WHERE (c.id IN (SELECT content FROM entries WHERE snapshot IN ({marks}))
                   OR c.id IN (SELECT dump_content FROM snapshots WHERE id IN ({marks})))
              AND c.id NOT IN (SELECT content FROM entries WHERE content IS NOT NULL
                               AND snapshot NOT IN ({marks}))
              AND c.id NOT IN (SELECT dump_content FROM snapshots WHERE dump_content IS NOT NULL
                               AND id NOT IN ({marks}))""", (*remove,) * 4).fetchone()
    else:
        rows = (0, 0)
    leftover, leftover_bytes, _ = orphans(db)
    return {"keep": keep, "remove": remove, "files": rows[0] + len(leftover),
            "bytes": rows[1] + leftover_bytes, "flagged": flagged(db), "policy": any(policy.values())}


def describe_preview(p):
    if not p["policy"]:
        text = "No retention policy is set (KEEP_*): every snapshot is kept."
    elif p["remove"]:
        text = (f"Would remove snapshots {', '.join(map(str, p['remove']))} and keep "
                f"{', '.join(map(str, p['keep']))}.")
    else:
        text = f"The policy keeps all {len(p['keep'])} complete snapshots."
    if p["files"]:
        text += f"\nThat frees {p['files']:,} files ({human(p['bytes'])}) in the channel."
    for s, reason in p["flagged"]:
        text += f"\nSnapshot {s} is flagged: {reason}. Confirm it before pruning."
    return text


async def prune(config, db, tg, policy, publish):
    """Remove the snapshots the policy drops, then delete contents nothing refers to.
    publish() uploads the new index. Returns the preview that was applied."""
    p = preview(db, policy)
    if p["flagged"]:
        s, reason = p["flagged"][0]
        raise BackupError(f"snapshot {s} is flagged ({reason}); look at it, then confirm it "
                          f"(`confirm {s}`, or /confirm {s} in Telegram) before pruning")
    with db:
        for s in p["remove"]:
            db.execute("DELETE FROM entries WHERE snapshot = ?", (s,))
            db.execute("DELETE FROM snapshots WHERE id = ?", (s,))
        ids, _, msgs = orphans(db)
        # The database forgets first; messages to delete wait in the trash, so a crash before
        # they are deleted only leaves garbage that the next prune removes.
        db.executemany("INSERT OR IGNORE INTO trash VALUES(?)", [(m,) for m in msgs])
        for cid in ids:
            db.execute("DELETE FROM parts WHERE content = ?", (cid,))
            db.execute("DELETE FROM hashcache WHERE content = ?", (cid,))
            db.execute("DELETE FROM contents WHERE id = ?", (cid,))
        db.execute("""DELETE FROM paths WHERE id NOT IN (SELECT path FROM entries)
                      AND id NOT IN (SELECT path FROM hashcache)""")
    await empty_trash(db, tg)
    if p["remove"] or ids:
        await publish()
    log.info("Pruned %d snapshots and %d files (%s)", len(p["remove"]), len(ids), human(p["bytes"]))
    return p


async def empty_trash(db, tg):
    msgs = [m for m, in db.execute("SELECT msg_id FROM trash")]
    for i in range(0, len(msgs), 100):
        batch = msgs[i:i + 100]
        await tg.delete(batch)
        with db:
            db.executemany("DELETE FROM trash WHERE msg_id = ?", [(m,) for m in batch])


def confirm(db, snapshot):
    row = db.execute("SELECT flagged FROM snapshots WHERE id = ?", (snapshot,)).fetchone()
    if not row:
        raise BackupError(f"there is no snapshot {snapshot}")
    if not row[0]:
        raise BackupError(f"snapshot {snapshot} is not flagged")
    with db:
        db.execute("UPDATE snapshots SET flagged = '' WHERE id = ?", (snapshot,))
