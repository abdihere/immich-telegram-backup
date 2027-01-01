# Set up a backup

Run the tool on the Linux host that can read Immich's original files and database dumps.
Keep a second copy of the gallery elsewhere. Telegram can remove a channel or account.

## Prepare the channel and the host

1. Follow [the credential setup](../README.md#setup) through step 6. Use a separate
   private channel and bot for each installation. Keep the passphrase, Telegram app
   credentials, bot token and channel ID somewhere you can reach after losing this host.
2. Give the bot permission to post, edit, pin and delete channel messages. Use an Immich
   admin API key with `job.create`, `maintenance` and `queue.read`. Add `user.read` and
   `notification.create` for Immich notifications and `asset.read` for repair.
3. Set `UPLOAD_LOCATION` to the absolute **host** path containing `upload/`, `backups/`,
   `library/` and `profile/`. If Immich puts them on different disks, present them under
   that same directory structure. External libraries need their own backups.
4. Choose `BACKUP_MODE` before the first snapshot. The default encrypts media. In
   `plain` mode Telegram and channel members can see originals, filenames and paths.
   The database dump and index are encrypted in both modes.
5. Keep the state folder private and on persistent storage. It contains the local
   SQLite index, Telegram sessions, pending database dumps and any web restores.
   Allow space for a dump, index copies and approximately 1 GiB per parallel upload.
   The account running the container needs read access to media and write access to state.

Choose one service manager per installation. Both options below use host networking, so
`http://localhost:2283` and a loopback Telegram proxy refer to the host. Do not run two
services or independent writers against one channel.

## Shell wrapper

The wrapper builds locally with Docker or `ENGINE=podman`, runs as your UID and GID and
supports removable media. It uses `$XDG_STATE_HOME/immich-telegram-backup` or
`~/.local/state/immich-telegram-backup` by default. To override it, export `STATE_DIR` in
your shell before running any commands.

```bash
./immich-backup check
./immich-backup service start
./immich-backup service logs
```

After configuration changes run `./immich-backup service restart`. To stop it run
`./immich-backup service stop`. For manual use without a service, run
`./immich-backup backup` when Immich is up and `./immich-backup upload` to resume.

For a systemd user unit, `IMMICH_UNIT=immich ./immich-backup stop` takes a snapshot,
stops the unit only on success and hands off the upload. For a different supervisor,
[stop-after-snapshot](../contrib/stop-after-snapshot) runs a stop command you supply.
For example, from Immich's own Compose directory, use
`/path/to/contrib/stop-after-snapshot docker compose stop`. Without the backup service
the example keeps uploading in the foreground.

## Docker Compose

Use [Compose 2.30 or newer](https://docs.docker.com/compose/how-tos/environment-variables/set-environment-variables/#use-the-env_file-attribute)
for raw environment files. The project uses the same unquoted values as the wrapper.
In the backup project's `.env`, set `BACKUP_UID` and `BACKUP_GID` to the numeric output
of `id -u` and `id -g`. Set `TZ` to your time zone for local scheduling. Set
`STATE_DIR` to an absolute path if you want to override the default shown below.

```bash
install -d -m 700 "$HOME/.local/state/immich-telegram-backup"
docker compose config --quiet
docker compose build
docker compose run --rm backup check
docker compose up -d
docker compose logs -f backup
```

Create the state path you actually configured. Compose refuses to create missing bind
sources, including a missing library. `config --quiet` validates the file without
printing the resolved credentials. Keep the full output of `docker compose config`
private.

The base [compose.yaml](../compose.yaml) builds the checkout. If you have a
[published release](RELEASING.md), set `BACKUP_IMAGE` to its full tag or digest, for
example `ghcr.io/abdihere/immich-telegram-backup:vX.Y.Z` with a real version substituted.
Use the image overlay for **every** command, skipping the build.

```bash
export COMPOSE_FILE=compose.yaml:compose.image.yaml
docker compose pull
docker compose run --rm backup check
docker compose up -d
```

Compose binds the library directly. Stop the container before unmounting that disk.
By default the service and one-off commands have a read-only library even if the
application flags are enabled. To opt into web repairs, append
`compose.writable.yaml` to the list of files. This overlay turns on both write flags
and makes the whole library writable until the service is recreated without it.

```bash
# Local build with web repair enabled
COMPOSE_FILE=compose.yaml:compose.writable.yaml docker compose up -d --force-recreate
# Return to the read-only local build
COMPOSE_FILE=compose.yaml docker compose up -d --force-recreate
```

Use `docker compose up -d --force-recreate` after editing settings, adding `--build`
after updating source. `docker compose down` leaves the host state folder intact.
For one-off commands use `docker compose run --rm backup status` or replace `status`
with a [CLI command](../README.md#use). Use the dashboard or bot to submit jobs to
the running service. The wrapper's systemd and service management commands apply
only to the shell wrapper.

## First run and acceptance check

- During `check`, post in the private channel if prompted. The check briefly pins a
  test file, downloads it, deletes it and restores the previous pin. Run it while
  other writers are idle. It can send test notifications.
- For bot commands, send `/start` in a private chat with the bot, put the returned
  ID in `TG_OWNER_ID`, restart or recreate the service, then send `/start` again.
- Open <http://127.0.0.1:8283> on the host. Review [dashboard access](../README.md#web-dashboard)
  before allowing other devices to connect. Starting the service can resume unfinished
  uploads by default. New scheduled backups and automatic pruning are opt-in.
- When ready, choose **Back up now**. Wait for a complete snapshot, review any warnings,
  and check that the channel has a pinned index. Click **Run verification** and perform a
  [test restore](RESTORE.md#test-a-file) before relying on this copy.
