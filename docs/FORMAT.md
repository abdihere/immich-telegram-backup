# Telegram backup format v2

This describes the files written by [index.py](../immich_telegram_backup/index.py),
[crypto.py](../immich_telegram_backup/crypto.py) and [backup.py](../immich_telegram_backup/backup.py).
The SQLite schema version is 2. The encrypted stream framing has its own version, 1.
All byte counts in this document are exact. Integers in the stream are unsigned and
big-endian. MiB means 1,048,576 bytes and GiB means 1,073,741,824 bytes.

## Find the manifest

The channel pin normally points to an index document named `index-YYYYMMDD-HHMMSS.bin`.
An older index message can also be used. Telegram message IDs are scoped to that channel.
Captions, upload order and filenames are for display. Only the index maps files to messages.

| Offset | Length in bytes | Index document |
| --- | ---: | --- |
| 0 | 8 | ASCII `IMTGIDX2` |
| 8 | 16 | Random salt |
| 24 | Remaining | One encrypted stream containing a gzip-compressed SQLite database |

Encode the passphrase as UTF-8 exactly as supplied, without normalization or an added
newline. Derive 32 bytes with scrypt using the 16 salt bytes, N = 131072, r = 8 and
p = 1. The implementation allows 256 MiB of memory for this operation. Use this key
for the index and all encrypted messages referenced by it. The same salt persists
across snapshots. Decrypt and authenticate the stream, decompress gzip, then open
the SQLite file read-only. Require `meta.version = 2` and a matching `meta.salt`.

## Encrypted stream

Each encrypted document part is a separate stream. The first 8 bytes are ASCII
`IMTGENC1`. The next 16 bytes are a random stream ID. The remaining bytes consist
of one or more AES-256-GCM records. Each record has the following fields in order.

| Field | Length in bytes |
| --- | ---: |
| Random nonce | 12 |
| Ciphertext | 0 to 1,048,576 |
| GCM authentication tag | 16 |

There are no record lengths or padding. Read up to 1,048,604 bytes per record. All
records except the last hold exactly 1 MiB of plaintext. A full record can be the
last record, so check for more bytes before choosing the final flag. The additional
authenticated data for each record is the following 25-byte concatenation.

```text
stream_id[16] || record_number_be[8] || final_flag[1]
```

The record number starts at 0 for each stream. The final flag is byte 0x01 on the
last record and 0x00 otherwise. Use each record's nonce and the derived key. Reject
truncated headers, records shorter than 28 bytes, a missing final record and any
authentication failure. Keep output temporary until all checks pass.

An empty file has one final record with zero ciphertext. A file ending exactly on
a segment boundary has no extra record. An encrypted part of plaintext length L has
`24 + L + 28 × max(1, ceil(L / 1048576))` bytes.

| Plaintext bytes | Encrypted stream bytes |
| ---: | ---: |
| 0 | 52 |
| 1 | 53 |
| 1,048,576 | 1,048,628 |
| 1,048,577 | 1,048,657 |

These sizes exclude the outer 24 bytes of an index document. Media in plain mode
has no framing. Database dumps and indexes always use encrypted streams.

## SQLite tables

The [schema](../immich_telegram_backup/index.py) is authoritative for column types.
All stored SHA-256 and SHA-1 hashes are lowercase hexadecimal digests of plaintext.
Sizes in the index count plaintext bytes. Times in `snapshots` are ISO 8601 strings
with a UTC offset. File modification times are Unix nanoseconds.

| Table | Fields used in recovery |
| --- | --- |
| `meta` | Key/value rows. `version` is an integer. `mode` is `encrypted` or `plain`. `salt` and `check` are blobs. `verified` is optional. |
| `snapshots` | `id`, `created`, `status`, `dump` (filename), `dump_content` (content ID), `completed`, `warnings`, `flagged`. Older indexes may lack `flagged`. |
| `paths` | `id` maps to a `path` relative to the media root. |
| `entries` | One row per (`snapshot`, `path`) ID pair, with `size`, `mtime_ns` and `content`. Pending entries may have a null content ID. |
| `contents` | `id`, unique `sha256`, `sha1`, `size`, `encrypted` and `complete`. The last two are 0 or 1. |
| `parts` | One row per (`content`, `n`) pair with a channel `msg_id`, `size` and part `sha256`. |

`meta.check` is an independent AES-256-GCM encryption of ASCII `ok` with the same key,
a 12-byte nonce prefix, no additional authenticated data and a 16-byte tag suffix.
It is used when opening the local index. The local `index.db` itself is ordinary SQLite.
`hashcache` speeds up backups and `trash` tracks pending deletions. Neither table is
needed for recovery.

## Reassemble a snapshot

1. Choose the highest `snapshots.id` with status `complete` unless restoring a particular
   snapshot. Review `warnings` and `flagged`. A complete snapshot can have omissions.
   Indexes published during long uploads may also contain `uploading` or `repairing` rows.
2. Read the manifest, substituting the selected ID for the parameter.

   ```sql
   SELECT p.path, e.size, e.mtime_ns, e.content, c.complete, c.encrypted, c.sha256
   FROM entries AS e
   JOIN paths AS p ON p.id = e.path
   LEFT JOIN contents AS c ON c.id = e.content
   WHERE e.snapshot = ?
   ORDER BY p.path;
   ```

3. Handle `snapshots.dump_content` as another content ID with destination
   `backups/<snapshots.dump>`. The plaintext dump is already a gzip file. Preserve the
   filename and bytes for Immich. Report missing or incomplete content.
4. For each distinct complete content ID read `parts` in ascending `n` order, starting
   at zero with no gaps. Fetch each document by `msg_id`. The current writer splits
   files at 1 GiB of plaintext per message and writes at least one part. Use the indexed
   sizes for recovery. Decrypt each part independently if `contents.encrypted = 1`.
5. Check every part's plaintext size and SHA-256. Concatenate the plaintext in order,
   then check the whole file against `contents.size` and `contents.sha256`. SHA-1 is
   recorded for matching Immich originals during repair.
6. Place the verified file at each referring path, setting its own `mtime_ns`.
   Reject absolute paths, parent traversal and destinations escaping the recovery
   directory. Preserve existing conflicting files. For a full restore ensure the
   `.immich` markers described in [restore.py](../immich_telegram_backup/restore.py)
   are present before following the [restore guide](RESTORE.md).

Pruning can remove messages referenced by historical indexes. An older pin cannot
recover deleted message bytes. Keep another independent backup.
