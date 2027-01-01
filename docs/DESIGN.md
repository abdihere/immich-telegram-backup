# Design

This document covers the backup service and its storage model. For deployment and
recovery, see [Setup](SETUP.md) and [Restore](RESTORE.md).

## Goals

- Back up an Immich server to a private Telegram channel, so that the channel plus a passphrase
  are enough to rebuild the whole gallery.
- Every backup is consistent with a database dump taken at the same time.
- Work for servers that are not always on: manual backups are the main path, automatic ones are
  optional.
- Go both ways: rebuild a gallery from scratch, or heal a damaged library in place.
- Three ways to interact: a web UI, a Telegram bot and Immich's own notifications.

Telegram is not a backup service and can remove channels or accounts. This tool should be one
copy of several, not the only one.

## Overview

One long-running container. It contains:

- a job runner that makes snapshots, uploads files, prunes, verifies, restores and heals;
- a Telegram client ([Telethon](https://github.com/LonamiWebs/Telethon), with a bot token over
  MTProto, which allows 2 GB files instead of the Bot API's 50 MB) that uploads to the channel and
  answers bot commands;
- a small web server for the UI.

It talks to Immich only through Immich's HTTP API with a scoped API key: no database password,
no `pg_dump`, no Docker socket. It needs these permissions: `job.create` (to start a database
dump), `maintenance` (to list dumps and read integrity reports), `queue.read` (to see when the dump
is done), `asset.read` for healing, and `user.read` and `notification.create` for notifications.

The container's life is separate from Immich's. It keeps running when Immich is stopped, so the
web UI and bot stay available, and an upload that started while Immich was running can finish
after Immich stops. Its state lives in its own volume, not on the photo disk.

The library is mounted read-only by default. The wrapper uses `rslave` propagation
so that removable disks can be unmounted while the tool is idle. Compose binds the
library directly and must be stopped before unmounting. If the library disappears during
a run, the run pauses and resumes when it comes back. CLI restore writes to a separately
mounted destination. Web
restores use a fresh directory in the state volume. A writable library requires
`LIBRARY_WRITABLE=true` and either `heal --yes` or an explicit service opt-in with
`WEB_ALLOW_HEAL=true`.

## Snapshots

A snapshot is one database dump plus a manifest: every backed-up path with its size,
modification time, SHA-256 and SHA-1 at that moment. Making one:

1. Check that Immich answers and the library is mounted.
2. Ask Immich for a fresh dump (`POST /api/jobs` with `backup-database`) and wait until it shows
   up in `GET /api/admin/database-backups`. Immich writes it in its own format, so Immich's
   *Restore from backup* screen lists it. The dump is copied into the tool's state at once, so the
   snapshot survives Immich pruning its old dumps before a long upload finishes.
3. Scan the library *after* the dump. Immich writes an asset's file before it adds the database
   row, so every asset in the dump is on disk. Files added later are harmless extras.
4. Upload the dump and every file whose content is not in the channel yet.
5. Mark the snapshot complete once everything in it is in the channel, publish the index, and
   notify.

An interrupted snapshot stays incomplete and resumes when the library and network are back. A
newer snapshot replaces an incomplete one, because it covers everything the older one had.

Backed up: `library`, `upload`, `profile` and the snapshot's dump. Not backed up: thumbnails and
transcoded videos, which Immich regenerates, and external libraries.

### Triggers

All three can be used together:

- manual: web UI, bot command or CLI;
- when Immich comes up and the newest complete snapshot is older than a set number of days;
- daily at a set time, while Immich is running.

If a backup is requested while Immich is off, the tool says so and can queue it for when Immich
starts. The service never starts or stops Immich itself. The optional
[stop-after-snapshot script](../contrib/stop-after-snapshot) runs a user-supplied stop
command after a successful snapshot, then requests an upload.

## Storage in Telegram

Each file is one message, stored once per content (by SHA-256), however many paths or snapshots
refer to it. Files above 1 GiB are split into parts (Telegram allows bots 2 GB per file;
smaller parts lose less when an upload is interrupted). Each part is recorded as soon as it is
uploaded, so an interrupted upload continues with the next part. Telegram limits how many messages a
bot may send to a channel (about 20 a minute), which matters only for many small files; the upload
speed of the connection is usually the real limit. Uploads can run in parallel (`PARALLEL_UPLOADS`, 1
to 4, each over its own connection, since Telegram connections are often limited one by one) and
can be capped in speed (`UPLOAD_LIMIT`).

Two modes, chosen per installation at the first backup and recorded in the index. Changing mode
later means uploading everything again.

| | Encrypted (default) | Plain |
| --- | --- | --- |
| Photos and videos | Encrypted, random message names | Original file names, path in the caption, previews in Telegram |
| Database dump and index | Encrypted | Encrypted |
| Who can see the photos | Only someone with the passphrase | Anyone with access to the channel, and Telegram |

The dump and the index are always encrypted: the dump contains every user account and all
metadata.

### Encryption

A key is derived from the passphrase with scrypt and a random salt stored in the index. Files are
encrypted with AES-256-GCM in independent segments, so large files can be streamed and partly
restored. The [format specification](FORMAT.md) covers the encrypted stream, SQLite
schema and how to reassemble a snapshot.

### Index

A SQLite database: stored contents (hash to messages), snapshots and their manifests, and
settings such as the mode and the salt. After every snapshot, and regularly during long ones, it is
encrypted, uploaded and pinned in the channel. A new machine recovers its state from the pinned
message; older index messages allow going back further.

## Deleted files and retention

A file deleted from Immich drops out of the next snapshot, but older snapshots still refer to it,
so it stays restorable from them. Immich's trash adds a grace period: trashed assets stay on disk
and keep being backed up.

Retention decides which snapshots to keep. The default is to keep all of them. It can be set like
restic or borg: keep the last N, and one per day, week and month for a number of each. A stored
file that no kept snapshot refers to is an orphan; prune deletes its messages. Prune shows what it
would delete before it does, and reports what it deleted.

Mass-deletion guard: if a new snapshot lacks more than a set share of the files of the one before
(a half-mounted disk, an accident, ransomware), it is flagged, pruning stops, and the owner is
notified until they confirm.

Prune forgets first and deletes after: removed snapshots and their orphans leave the index in one
transaction, and their message IDs go to a `trash` table. Messages are then deleted and taken out
of the trash; after a crash the next prune deletes what is left. The newest complete snapshot and
unfinished snapshots are never pruned.

## Restore and heal

### Rebuild from scratch

1. Start the tool with the same settings. It recovers its index from the pinned message.
2. Pick a snapshot. Its files are restored into an empty `UPLOAD_LOCATION`, with every hash
   checked, resuming if interrupted, and with the marker folders Immich checks for.
3. Restore the database from the snapshot's dump with Immich's *Restore from backup* (later
   possibly automated through Immich's maintenance API).
4. Start the thumbnail and transcoding jobs in Immich.

### Heal a damaged library

While Immich keeps running:

- `heal` reads Immich's integrity reports (`missing_file`, `checksum_mismatch`, `untracked_file`)
  and compares the library with the newest complete manifest unless given `--reports-only`.
- For each candidate, an exact path search in Immich checks whether there is still a unique
  active internal original. This avoids undoing intentional deletions or moves.
- The good copy is found by SHA-1, the checksum Immich keeps for every asset, so it is found even
  if the asset's path has changed since.
- First a preview, then `--yes` to apply. After the download passes the restore checks,
  the command rechecks Immich and the local path. A damaged file is moved to a private
  quarantine directory. The verified copy is linked into place only if the path is free.
- Untracked files (on disk but unknown to Immich) are only reported.
- A damaged database is fixed by restoring a snapshot's dump; files are not touched.

### Verify

Checks that every message still exists in the channel with the right size, downloads a random
sample and checks its hash. Damaged content is marked incomplete, and the snapshots that refer to
it are set to `repairing`; the next upload sends those files again from disk. A file that has
changed on disk since is not substituted: an old snapshot must restore what it had, so that file
is removed from the snapshot with a warning. The service verifies every `VERIFY_EVERY_DAYS`.

## Interaction

| | What it does |
| --- | --- |
| Web UI | Status, live progress (speed, time left), snapshots, *Back up now*, pause and resume, verify, prune preview, restore and heal, log |
| Telegram bot | Direct messages to the owner on start, finish and failure; commands `/status`, `/backup`, `/upload`, `/pause`, `/resume`, `/verify`, `/prune`, `/confirm`; obeys only the owner's Telegram user ID |
| Immich notifications | Snapshot complete or failed, and warnings such as an old last snapshot or a flagged mass deletion |
| CLI | The same actions, run inside the container |

The web UI listens on 127.0.0.1 port 8283 by default. Other bind addresses require a
password. A reverse proxy can provide HTTPS. The dashboard serves local static assets and
forwards API calls to the service event loop. Pruning and applying repairs need single-use
preview tokens. The service checks retention again under the job lock and rechecks asset
checksums and local files before applying repairs.

## Roadmap

1. Core: settings, Immich API client, snapshots, one message per file in both modes, the index,
   resume, restore from the CLI. **Done.**
2. Notifications: Telegram bot and Immich, the service with its triggers. **Done.**
3. Retention: prune, mass-deletion guard, verify. **Done.**
4. Heal from the CLI. **Done.**
5. Web UI. **Done.**
6. Publishing. [Compose](../compose.yaml), setup and restore guides, and the
   [CI workflow](../.github/workflows/ci.yml) are prepared. The first
   [versioned amd64 and arm64 release](RELEASING.md) is pending.
