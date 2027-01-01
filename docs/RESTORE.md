# Restore a gallery or a single file

Recovery needs the channel, bot token, Telegram app ID and hash, channel ID and original
passphrase. Immich can be offline. On a new host, prepare the [settings](SETUP.md) and
an existing, empty `UPLOAD_LOCATION` directory. For a restore alone you can leave
`IMMICH_API_KEY` and `TG_OWNER_ID` empty. Keep the service stopped on the new host until
you have checked the recovery. Pause pruning on any other host during the restore.

## Test a file

Use a fresh directory outside the live library. Replace the path with a known
library-relative prefix from the snapshot. Paths match by prefix, including partial
filenames. Confirm that the expected file was actually restored.

```bash
out=$(mktemp -d)
./immich-backup restore "$out" --path upload/USER_ID/path/to/photo.jpg
```

With Compose, use the same file selection as in [setup](SETUP.md), and mount the
destination explicitly for the one-off command.

```bash
out=$(mktemp -d)
docker compose run --rm -v "$out:/restore" backup restore /restore --path upload/USER_ID/path/to/photo.jpg
```

Open the restored file and compare it with the known original using `cmp`. For a
recovery drill, do the restore with a separate empty state directory to exercise
pinned-index recovery. If the bot hasn't seen the channel on this host, post any
message there when prompted. Do not change the pin.

## Select a snapshot

- By default, the tool uses the newest **complete** snapshot in the local index.
  Without a local index it downloads the pinned one. Restore uses a temporary copy
  and does not install that index as the new local backup state.
- To recover a deletion, use `--snapshot 3` with the ID of a snapshot from before the
  deletion. Use `./immich-backup status` or the dashboard to list local snapshot IDs.
- If the pin is missing or wrong, find a message named `index-*.bin` in the channel
  and pass its Telegram message number with `--index 1234`. This overrides the local
  index. A snapshot ID and an index message number are different identifiers.
- An older index can refer to messages removed by pruning. An explicitly selected
  incomplete snapshot can supply only the files already uploaded. Review warnings
  and missing files before using any dump.

## Rebuild on a clean host

1. Reserve enough free space for all restored paths, the database dump and a temporary
   downloaded part. Repeated content can occupy multiple files on disk. Use a fresh
   destination. Keep any damaged library and database separate.
2. Restore the entire snapshot without a path filter. Substitute the absolute host
   path intended for the new Immich media root.

   ```bash
   target=/srv/recovered-immich
   mkdir -p "$target"
   ./immich-backup restore "$target"
   # Or with Compose
   # docker compose run --rm -v "$target:/restore" backup restore /restore
   ```

   The dashboard can also restore into a new `restore-*` folder under the state
   directory. Without local history, use **Restore from pinned index**. The results
   show the destination. Move the recovered tree, including hidden markers, to
   the new media root before starting Immich.
3. Check the result and confirm that `backups/` contains the selected `.sql.gz` dump.
   The tool checks downloaded parts and whole files against the index. Running the
   same CLI command into the same directory resumes a restore. Existing files with
   matching size and modification time are skipped. Conflicting files are left in
   place and reported. Resolve conflicts separately and repeat until complete.
4. Start a fresh Immich installation with its `UPLOAD_LOCATION` pointing to the restored
   tree. Use a compatible Immich version, preferably the one in the dump filename.
   Check access to the folders using Immich's container user. Follow
   [Immich's restore instructions](https://docs.immich.app/administration/backup-and-restore/#restore-from-onboarding)
   to choose **Restore from backup** on the welcome screen and select the matching dump.
   Restoring a database replaces the current database. Check the target instance before
   confirming.
5. Run the thumbnail generation and video transcoding jobs for all assets. Reconnect any
   external libraries separately. Check a sample of photos, videos and albums and review
   Immich's integrity report. Start automated backups again only after validating the
   restored installation and its settings.

If the database is healthy and only a few originals are damaged, use the
[repair preview](../README.md#repair-missing-or-damaged-originals) instead of rebuilding.
