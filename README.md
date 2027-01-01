# Immich backup to Telegram

Consistent, encrypted backups of an [Immich](https://immich.app) server in a private Telegram
channel. Each backup is a snapshot: a fresh database dump made by Immich plus every photo and
video, so a whole gallery can be rebuilt from the channel and a passphrase.

Manage backups from the command line, the [web dashboard](#web-dashboard) or a Telegram bot.
The [setup guide](docs/SETUP.md) covers the shell wrapper and Docker Compose. Both build
from this checkout by default.

Telegram is not a backup service and can remove channels or accounts. Keep another copy
elsewhere.

## How it works

1. Immich dumps its database (through its API), and the dump is kept.
2. The library is scanned: `library`, `upload` and `profile` under Immich's `UPLOAD_LOCATION`.
   Immich writes a file before its database row, so everything in the dump is on disk.
3. The dump and every file whose content is not in the channel yet are uploaded, one message per
   file. Identical files are stored once; files over 1 GiB are split into parts.
4. An index (SQLite, encrypted) of every snapshot is uploaded and pinned. A new machine recovers
   from it.

Uploads resume where they stopped, file by file. Older snapshots stay restorable, so a photo
deleted from Immich can still be restored from a snapshot made before.

Two modes, chosen at the first backup:

- **encrypted** (default): photos and videos are encrypted (AES-256-GCM, key derived from your
  passphrase with scrypt) and get random names.
- **plain**: photos and videos keep their names and can be viewed in the channel, by anyone who
  can see it, and by Telegram.

The database dump and the index are always encrypted. The [backup format](docs/FORMAT.md)
documents how to read the index and reassemble files.

## Setup

The commands below use the shell wrapper with Docker (or Podman with `ENGINE=podman`)
on the machine that runs Immich. For [Docker Compose](compose.yaml), follow steps 1–6
then continue with the [Compose setup](docs/SETUP.md#docker-compose).

1. **Telegram API ID:** sign in at <https://my.telegram.org>, open *API development tools* and
   create an app. Note the API ID and hash.
2. **Bot:** send `/newbot` to [@BotFather](https://t.me/BotFather) and copy the token.
3. **Channel:** create a *private* channel. Add the bot as an administrator that can post,
   edit, delete and pin messages.
4. **Channel ID:** open the channel in <https://web.telegram.org/a/>; the address ends in the ID,
   such as `#-1001234567890`. Or copy a post's link: for `https://t.me/c/1234567890/5` the ID is
   `-1001234567890`.
5. **Immich API key:** in Immich, *Account Settings → API Keys → New API Key*, with the
   permissions `job.create`, `maintenance` and `queue.read`, and for notifications in Immich also
   `user.read` and `notification.create`. Add `asset.read` for library repair. Use an admin account.
6. **Settings:**

   ```bash
   cp .env.example .env && chmod 600 .env
   ```

   Fill it in. If Telegram needs a proxy, set `TG_PROXY`, e.g. `socks5h://127.0.0.1:1080`.

7. **Test:**

   ```bash
   ./immich-backup check
   ```

   The first run on a machine asks you to post any message in the channel: a bot learns a private
   channel's access hash only from a post there.

8. **The bot** (optional, recommended): start the service, then talk to your bot.

   ```bash
   ./immich-backup service start
   ```

   1. In Telegram, open your bot (the link BotFather gave you, or search its user name) and send
      `/start`. It answers with your Telegram user ID.
   2. Put that number in `.env` as `TG_OWNER_ID` and restart the service:
      `./immich-backup service restart`.
   3. Send `/start` again. The bot now answers only you, and can message you: a bot may only
      write to people who have written to it first.

   Without the service, `./immich-backup check` does step 3: it waits for your `/start`. It also
   sends a test notification to Telegram and Immich.

Keep the passphrase, API ID and hash, bot token and channel ID in a password manager. You need all
of them to restore on a new machine.

## Use

| Command | What it does |
| --- | --- |
| `immich-backup` | Make a snapshot and upload it |
| `immich-backup snapshot` | Only make the snapshot (seconds to minutes); upload it later |
| `immich-backup upload` | Upload unfinished snapshots; also continues an interrupted upload |
| `immich-backup status` | List snapshots and what is uploaded |
| `immich-backup restore DIR` | Restore the newest snapshot into DIR |
| `immich-backup check` | Test the settings and send a test notification |
| `immich-backup verify` | Check that every message is in the channel; download and check a sample |
| `immich-backup heal` | Preview repairs to the live library. Use `heal --yes` to apply them |
| `immich-backup prune` | Show what the retention policy removes; `prune --yes` removes it |
| `immich-backup confirm ID` | Confirm a snapshot the mass-deletion guard flagged |
| `immich-backup service start` | Start the service (also `stop`, `restart`, `logs`, `status`) |
| `immich-backup background` | Snapshot, then upload in the background |
| `immich-backup stop` | Snapshot, stop Immich's systemd user unit (`IMMICH_UNIT`), then upload in the background |

Immich has to be running for a snapshot; uploading and restoring do not need it. The first upload
of a large library can take days: it can be interrupted at any time and continues with
`immich-backup upload`, or by itself when the service runs. If one connection to Telegram is slow,
`PARALLEL_UPLOADS=3` uploads three files at once over separate connections; `UPLOAD_LIMIT` caps
the speed so the line stays usable. Each upload needs free space in the
state folder (`~/.local/state/immich-telegram-backup`) for one part (up to 1 GiB).

## Verify, retention and the mass-deletion guard

`verify` checks that every message is still in the channel with the right size, and downloads and
decrypts a random sample (`VERIFY_SAMPLE_MB`, 100 by default). Damaged files are uploaded again by
the next upload, from the library. The service verifies every `VERIFY_EVERY_DAYS` (7).

Every snapshot is kept unless you set a retention policy, like restic or borg:

```ini
KEEP_LAST=3
KEEP_DAILY=7
KEEP_WEEKLY=4
KEEP_MONTHLY=12
```

This keeps the newest 3 snapshots, and the newest snapshot of each of the last 7 days, 4 weeks and
12 months that have one (`KEEP_YEARLY` works the same). A snapshot is kept if any rule keeps it; the newest one always is. `prune` shows what would go,
`prune --yes` removes those snapshots and deletes the files no remaining snapshot needs. With
`AUTO_PRUNE=true` the service prunes after each backup.

A new snapshot is flagged if at least 20 files are missing and they account for more than
`GUARD_PERCENT` (default 10%) of the previous complete snapshot's files. You get a message,
and pruning stops until you `confirm` the snapshot. Check for a missing disk or accidental
deletion first. The older snapshots still hold the missing files.

## Repair missing or damaged originals

Use `heal` while Immich is running and its database is healthy. You need a complete snapshot
and an admin API key with `maintenance` and `asset.read`. The command uses exact path searches
available in Immich 3.2 and later. If paths in Immich's [integrity reports](https://docs.immich.app/administration/system-integrity/)
start with a different media folder, set `IMMICH_MEDIA_LOCATION` to that prefix in `.env`.
For example, use `upload` for `upload/library/admin/photo.jpg`. The default is `/data`.

```bash
./immich-backup heal                         # preview only
./immich-backup heal --reports-only          # faster, only files reported by Immich
./immich-backup heal --path upload/USER_ID/  # limit the preview to a path prefix
```

The full preview reads Immich's existing reports and hashes files in the newest complete
snapshot, even if their sizes and timestamps match. This can take a while. For each suspected
problem, it checks which original Immich still expects at that path. It uses Immich's checksum
to find the right version across snapshots, even if the file had a different name.
It skips untracked files, deleted assets, external libraries, and assets the key cannot see.

Review the preview, then set `LIBRARY_WRITABLE=true` in `.env` and repeat the command with
`--yes`, keeping the same filters. For example, `./immich-backup heal --path upload/USER_ID/ --yes`.
This recomputes the plan. The service has a separate opt-in for web repairs. The affected
folder must have its Immich mount marker and share a filesystem that supports hard links
with the root of `UPLOAD_LOCATION`. Allow temporary space for a file and one downloaded part.

Each replacement is downloaded and verified before the original is moved. Damaged files
stay under `UPLOAD_LOCATION/.immich-quarantine-*/`, with their relative paths intact.
The command prints the quarantine directory and leaves it for you to review. It never changes
Immich's database. Refresh the integrity reports in Immich after repair. If the database
itself is damaged, see [Restore](#restore).

## The service and the bot

`immich-backup service start` runs a container that keeps running, also across reboots, until
`immich-backup service stop`. While it runs, `backup`, `upload` and `background` are handed to it.
It:

- answers the bot: `/status`, `/backup`, `/upload`, `/pause`, `/resume`, `/verify`, `/prune`,
  `/confirm`, `/help`;
- messages you, and puts a notification in Immich, when a backup finishes or fails, and when the
  newest backup gets old (`STALE_WARN_DAYS`, 14 by default);
- continues unfinished uploads by itself (`AUTO_RESUME`), also after the library's disk was
  unmounted and mounted again;
- backs up by itself if you set it to: when Immich starts and the newest snapshot is older than
  `AUTO_BACKUP_AFTER_DAYS`, and every day at `AUTO_BACKUP_DAILY` while Immich runs.

A backup requested while Immich is off (`/backup`) starts as soon as Immich is running. The
service never starts or stops Immich itself.

With the wrapper's default read-only mount, the disk holding the library can be unmounted while the
service is idle. The folder above the disk is mounted with propagation, so a remounted disk
shows up again. Compose mounts the library directly. Stop its service before unmounting the disk.

## Web dashboard

While the service runs, open <http://127.0.0.1:8283> on the host. The dashboard shares the
job lock and upload controls with the CLI and bot. It refreshes every three seconds.

- **Overview** shows upload progress, speed and estimated time left. Start a backup, pause
  after the current file, resume an upload or verify the channel.
- **Snapshots** lists the history. Review flagged snapshots before confirming deletions.
  **Restore** downloads a complete snapshot and its database dump into a new private folder
  under `STATE_DIR` (default `~/.local/state/immich-telegram-backup`). Make room for the full
  library and a temporary part. Without a local index, **Restore from pinned index** uses
  the newest complete snapshot in Telegram. Use the CLI to choose another destination or
  resume into an existing one.
- **Recovery** shows restore results and library scans. Review the retention preview before
  pruning. The service checks the plan again before removing anything.
- **Activity** shows the latest 150 service log entries since startup.

Library scans are read-only by default. With the wrapper, to apply repairs from the dashboard, set both
`WEB_ALLOW_HEAL=true` and `LIBRARY_WRITABLE=true` in `.env` and restart the service. This
mounts the library itself read-write for the lifetime of the service. Stop the service before
unmounting that disk. Compose requires the [writable overlay](docs/SETUP.md#docker-compose).
To keep the service read-only, use [CLI repair](#repair-missing-or-damaged-originals).

Set `WEB_PORT=0` to disable the dashboard. Set `WEB_PASSWORD` to require a login with username
`admin`, including on a shared local machine. With no password, anyone who can connect locally
can run jobs. The service refuses a `WEB_HOST` other than `127.0.0.1` without a password.
The dashboard serves plain HTTP. For remote access, keep it on loopback, set a password
and put an HTTPS reverse proxy in front of it. Restart the service after changing settings.

## Restore

See the [recovery guide](docs/RESTORE.md) for a test restore, Compose commands and
instructions for rebuilding on a clean host.

```bash
./immich-backup restore DIR                          # newest snapshot
./immich-backup restore DIR --snapshot 3             # an older one (see `status`)
./immich-backup restore DIR --path upload/USER_ID/   # only some files
./immich-backup restore DIR --index MESSAGE_ID       # from an older index message
```

Restore verifies downloads and can resume in the same directory. It skips existing files
with matching size and modification time and reports conflicts. Without a local index
it uses the pinned index.

To rebuild a whole Immich:

1. Put this folder and a filled-in `.env` on the new machine.
2. Run `./immich-backup restore DIR`, where DIR is the new, empty `UPLOAD_LOCATION`. It also
   writes the snapshot's database dump into `DIR/backups` and creates the marker files Immich
   checks for.
3. Start a fresh Immich, choose **Restore from backup** on the welcome screen and pick that dump.
4. Run the thumbnail and transcoding jobs for all assets.

## Development

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -t .
shellcheck immich-backup contrib/test-image contrib/stop-after-snapshot
node --check immich_telegram_backup/static/app.js
python3 tests/check_compose.py
```

The tests run the real backup and restore code against a fake channel and a fake Immich server.
The [release guide](docs/RELEASING.md) covers testing the container and publishing
versioned amd64 and arm64 images.

## License

[GNU Affero General Public License v3.0](LICENSE)
