# Immich backup to Telegram

> **Work in progress.** This README describes the current version. A redesign with consistent
> snapshots, one message per file, a web UI, bot commands and Immich notifications is under way;
> see [docs/DESIGN.md](docs/DESIGN.md).

Encrypted, incremental backups of Immich in a private Telegram channel. Made for an
Immich that is started and stopped by hand: stopping it dumps the database, then uploads
whatever is new.

Telegram is not a backup service and can remove channels or accounts. Keep a second copy
elsewhere.

## Setup

1. **API ID:** sign in at <https://my.telegram.org>, open *API development tools*, create an app.
2. **Bot:** send `/newbot` to [@BotFather](https://t.me/BotFather) and copy the token.
3. **Channel:** create a *private* channel and add the bot as an administrator that can post,
   edit and delete messages.
4. **Channel ID:** post a message there and copy its link. For `https://t.me/c/1234567890/5`
   the ID is `-1001234567890`.
5. Fill in the settings:

   ```bash
   cp .env.example .env && chmod 600 .env
   ```

   If Telegram needs a proxy, set `TG_PROXY`, e.g. `socks5h://127.0.0.1:10808`. The container
   then uses the host network, so a proxy on the host's 127.0.0.1 works.

6. Test the connection:

   ```bash
   ./immich-backup check
   ```

   The first run on each machine asks you to post any message in the channel: a bot only learns
   a private channel's access hash from a post there. It is kept in `state/channel.json`.

7. Point the alias at the script in your NixOS or Home Manager config, with your real path:

   ```nix
   immich_down = "/path/to/immich-telegram-backup/immich-backup stop";
   ```

Save the passphrase, API ID and hash, bot token and channel ID in a password manager. You
need all of them to restore on a new machine.

## Use

| Command | What it does |
| --- | --- |
| `immich-backup stop` | Dump the database, stop Immich, upload in the background |
| `immich-backup` | Back up without stopping; also works while Immich is off |
| `immich-backup background` | Like `stop` but Immich keeps running; for long uploads |
| `immich-backup verify` | Check every bundle still exists and test-decrypt one |
| `immich-backup verify --repair` | Also re-upload lost files on the next run |
| `immich-backup restore DIR` | Restore everything into DIR, never overwriting files |
| `immich-backup restore DIR --path upload/` | Restore only paths that start like this |
| `immich-backup build` | Rebuild the image after changing the code |

Problems are posted to the channel. The upload log:

```bash
journalctl --user -u immich-telegram-upload
```

Stopping Immich any other way (`systemctl --user stop immich`, shutting down) skips the backup.
Wait for the upload to finish before unmounting the disk.

## Restore Immich

1. Put this folder and a filled-in `.env` on the new machine.
2. Run `./immich-backup restore DIR`, where DIR is the new, empty `UPLOAD_LOCATION`. Post a
   message in the channel when it asks.
3. Recreate the folders that are not backed up, with the marker files Immich checks for:

   ```bash
   cd DIR && mkdir -p thumbs encoded-video library profile && touch {thumbs,encoded-video,library,profile,upload,backups}/.immich
   ```

4. Start a fresh Immich, choose **Restore from backup** on the welcome screen and pick the
   newest dump. Versions before 2.5 need the
   [command line restore](https://docs.immich.app/administration/backup-and-restore/).
5. Run the thumbnail and transcoding jobs for all assets.

To go back to an earlier state, copy the link of an older `index-*.bin` message in the
channel. Its last number is the ID for `--index`.

## Good to know

- Covered: `library`, `upload`, `profile`, `backups`. Not covered: external libraries, and
  thumbnails and transcodes, which Immich regenerates.
- Each upload needs about 512 MB free for the bundle in `state/` (`PACK_SIZE_MB`).
- Restoring one photo downloads its whole bundle.
- An interrupted run continues where it stopped: run `immich-backup` again. At most one
  unfinished bundle is uploaded twice, even in the middle of a large video.
- The container runs as your user. Files it cannot read are skipped and reported.
- Photos deleted from Immich stay in the channel.
- If `state/` is lost, the next run recovers it from the pinned index. Leave that pin alone.

Tests: `python -m unittest`

## License

[GNU Affero General Public License v3.0](LICENSE)
