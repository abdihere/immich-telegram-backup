# Set up a backup

Run the tool on the Linux host that can read Immich's original files and database dumps.
Keep a second copy of the gallery elsewhere. Telegram can remove a channel or account.

## Credentials and paths

In a fresh checkout, create the private settings file once. Keep any existing `.env`
when upgrading. Leave values unquoted and use one setting per line.

```bash
test -e .env || install -m 600 .env.example .env
```

1. **Telegram app.** Sign in to <https://my.telegram.org>, open *API development tools*
   and create an app. Copy the ID and hash to `TG_API_ID` and `TG_API_HASH`.
2. **Bot.** Send `/newbot` to [@BotFather](https://t.me/BotFather). Save the token in
   `TG_BOT_TOKEN`. If Telegram needs a proxy, set `TG_PROXY`, for example
   `socks5h://127.0.0.1:1080`.
3. **Private channel.** Use a separate bot and channel for each installation. Make
   the bot an administrator with permission to post, edit, pin and delete messages.
   Set `TG_CHAT_ID` to the channel ID, including the minus sign. In
   [Telegram Web](https://web.telegram.org/a/), the channel URL ends in the ID,
   such as `#-1001234567890`. For a post link like `https://t.me/c/1234567890/5`,
   the channel ID is `-1001234567890`.
4. **Passphrase.** Choose a strong `BACKUP_PASSPHRASE`. Save it, the app credentials,
   the bot token and the channel ID somewhere accessible after losing this host.
   Without the passphrase you cannot recover the index or database dump.
5. **Immich.** In an admin account open *Account Settings → API Keys → New API Key*.
   Give the key `job.create`, `maintenance` and `queue.read`. Add `user.read` and
   `notification.create` for Immich notifications and `asset.read` for repair.
   Set `IMMICH_API_KEY` and check `IMMICH_URL` (default `http://localhost:2283`).
6. Set `UPLOAD_LOCATION` to the absolute **host** path containing `upload/`, `backups/`,
   `library/` and `profile/`. If Immich puts them on different disks, present them under
   that same directory structure. External libraries need their own backups.
7. Choose `BACKUP_MODE` before the first snapshot. The default encrypts media. In
   `plain` mode Telegram and channel members can see originals, filenames and paths.
   The database dump and index are encrypted in both modes.
8. Keep the state folder private and on persistent storage. It contains the local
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

### Prebuilt images

The base [compose.yaml](../compose.yaml) builds the checkout. To skip the build,
create the state directory as above and use the image overlay for **every** command.
You can put `COMPOSE_FILE` and `BACKUP_IMAGE` in the backup project's `.env` to persist
your selection. For registry access, use a full version tag or digest.

```bash
export COMPOSE_FILE=compose.yaml:compose.image.yaml
export BACKUP_IMAGE=ghcr.io/abdihere/immich-telegram-backup:v0.2.0
docker compose pull
docker compose run --rm backup check
docker compose up -d
```

For installation without registry access, download the matching Linux image archive
and `SHA256SUMS` from the [release](https://github.com/abdihere/immich-telegram-backup/releases/tag/v0.2.0)
into the project directory. Use `amd64` for x86-64 or `arm64` for AArch64.
Verify the selected file before loading it.

```bash
arch=amd64
file="immich-telegram-backup-v0.2.0-linux-$arch.tar.gz"
grep -F "  $file" SHA256SUMS | sha256sum -c - && docker load -i "$file"
export COMPOSE_FILE=compose.yaml:compose.image.yaml
export BACKUP_IMAGE=immich-telegram-backup:v0.2.0
docker compose run --rm backup check
docker compose up -d
```

### Mounts and repairs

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
with a [CLI command](USAGE.md#commands). Use the dashboard or bot to submit jobs to
the running service. The wrapper's systemd and service management commands apply
only to the shell wrapper.

## First run and acceptance check

- During the first `check`, post in the private channel if prompted so the bot can discover it.
  The check briefly pins a
  test file, downloads it, deletes it and restores the previous pin. Run it while
  other writers are idle. It can send test notifications.
- For bot commands, send `/start` in a private chat with the bot, put the returned
  ID in `TG_OWNER_ID`, restart or recreate the service, then send `/start` again.
  The bot can now send you messages and accepts commands only from that ID.
  Without the service, run `./immich-backup check` after setting the ID and send
  `/start` when prompted.
- Open <http://127.0.0.1:8283> on the host. Review [dashboard access](USAGE.md#web-dashboard)
  before allowing other devices to connect. Starting the service can resume unfinished
  uploads by default. New scheduled backups and automatic pruning are opt-in.
- When ready, choose **Back up now**. Wait for a complete snapshot, review any warnings,
  and check that the channel has a pinned index. Click **Run verification** and perform a
  [test restore](RESTORE.md#test-a-file) before relying on this copy.
