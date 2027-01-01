# Immich Backup to Telegram

[![Build and test](https://github.com/abdihere/immich-telegram-backup/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/abdihere/immich-telegram-backup/actions/workflows/ci.yml)
[![Latest release](https://img.shields.io/github/v/release/abdihere/immich-telegram-backup)](https://github.com/abdihere/immich-telegram-backup/releases/latest)
[![License](https://img.shields.io/badge/license-AGPL--3.0-blue)](LICENSE)

Back up your [Immich](https://immich.app) photos, videos and database to a private Telegram
channel. Restore a single photo, repair a damaged original or rebuild your gallery on a new host.

[Get started](#quick-start) · [Download for Linux](https://github.com/abdihere/immich-telegram-backup/releases/latest) · [Restore a backup](docs/RESTORE.md)

![Immich Backup dashboard showing four completed snapshots from a sample library](docs/dashboard.png)

## How it works

Each snapshot pairs a fresh Immich database dump with a list of your original files.
The first backup uploads the library. Later backups reuse identical files across
snapshots, even if you moved or renamed them.

- **Encrypt before upload.** Media is encrypted by default. The database dump and pinned recovery index are always encrypted.
- **Back up on your schedule.** Start from the dashboard, Telegram bot or CLI. Once the snapshot is ready, uploads can continue with Immich offline.
- **Resume interrupted transfers.** Large files upload in parts. Limit bandwidth or upload up to four files at once.
- **Catch missing files.** Verify the channel, preview repairs and review large deletions before old snapshots are pruned.

## Quick start

On the Linux host running Immich, install Docker and clone the release.

```bash
git clone --branch v0.2.0 --depth 1 https://github.com/abdihere/immich-telegram-backup.git
cd immich-telegram-backup
test -e .env || install -m 600 .env.example .env
```

[Fill in `.env`](docs/SETUP.md#credentials-and-paths) with your Telegram credentials,
private channel, Immich API key, library path and backup passphrase. Then run

```bash
./immich-backup check
./immich-backup service start
```

Open [the dashboard](http://127.0.0.1:8283) on the host and choose **Back up now**.
The wrapper builds locally. For prebuilt **amd64** and **arm64** images, follow
[Docker Compose setup](docs/SETUP.md#docker-compose).

> Keep your passphrase and Telegram credentials somewhere you can reach after losing the host.
> Telegram can remove a channel or account. Keep another independent backup and
> [test a restore](docs/RESTORE.md#test-a-file).

## Documentation

| Guide | What's inside |
| --- | --- |
| [Setup](docs/SETUP.md) | Credentials, Docker Compose, Podman and first backup |
| [Everyday use](docs/USAGE.md) | CLI, dashboard, bot commands, scheduling and retention |
| [Recovery](docs/RESTORE.md) | File restores, older snapshots and rebuilding Immich |
| [Library repair](docs/USAGE.md#repair-missing-or-damaged-originals) | Find and replace missing or damaged originals |
| [Design](docs/DESIGN.md) · [Backup format](docs/FORMAT.md) | Storage, encryption and the SQLite index |
| [Development and releases](docs/RELEASING.md) | Run the tests, build images and publish a version |

Licensed under the [GNU Affero General Public License v3.0](LICENSE).
