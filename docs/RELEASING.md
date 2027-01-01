# Build and release

The [GitHub Actions workflow](../.github/workflows/ci.yml) checks pull requests,
pushes to `main`, manual runs and version tag pushes. Only a push of a tag in the
form `vX.Y.Z` with three numeric components publishes an image. A manual run is
useful for testing the workflow without publishing.

## Local checks

To run the Python suite directly, install the dependencies in a virtual environment.

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -t .
```

For the full checks, run from the repository root on Linux with Docker, Docker Compose 2.30+, Python,
Node.js, ShellCheck and actionlint installed.

```bash
shellcheck immich-backup contrib/test-image contrib/stop-after-snapshot
node --check immich_telegram_backup/static/app.js
actionlint .github/workflows/ci.yml
python3 tests/check_compose.py
docker build --provenance=false -t immich-telegram-backup:test .
contrib/test-image immich-telegram-backup:test
```

The Compose checks copy the templates to a temporary directory and supply synthetic
settings. The image test runs without external networking, as an unprivileged user
with a read-only filesystem, writable temporary storage and the test suite mounted
read-only. It checks runtime imports and dashboard assets before running the tests
against a fake Immich server and local message files.

## Publish a version

1. Review the changes to the backup format, supported settings and recovery guide.
   Set the package version in `immich_telegram_backup/__init__.py` and merge the
   reviewed changes to `main`. Confirm both native Linux builds pass. The workflow
   checks that each image reports the tag's version without the leading `v`.
2. On the intended commit, create and push a new annotated release tag. For example,
   for version 1.2.3 run `git tag -a v1.2.3 -m "Release 1.2.3"` followed by
   `git push origin v1.2.3`. This publishes container artifacts.
3. Watch **Build and test** in Actions. The amd64 and arm64 jobs each save the image
   they tested. The publishing job requires both and the configuration checks. It
   uses the repository's `GITHUB_TOKEN` with `packages: write`, uploads the two images
   under commit-and-architecture tags and creates a single version tag. The workflow
   checks the resulting manifest for both platforms. It does not move a `latest` tag.
4. The same job uses `contents: write` to create a draft GitHub release. It attaches
   both compressed Docker images and `SHA256SUMS`. The draft contains the registry
   manifest, including the digest. Check the assets before publishing the draft.
5. Check the package visibility on the first release. [GitHub's container registry](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry)
   defaults new packages to private. Make the package public in its settings for
   anonymous pulls. Check the version with a clean Docker configuration before
   advertising the release.

```bash
image=ghcr.io/abdihere/immich-telegram-backup:v1.2.3
docker buildx imagetools inspect "$image"
docker run --rm --network none "$image" --version
```

Use the full image name or its digest as `BACKUP_IMAGE` in the
[Compose image overlay](SETUP.md#docker-compose). Replace the draft text with release
notes including the digest, links to the matching guides and any migration or rollback
instructions. Publish the draft with `gh release edit v1.2.3 --draft=false --notes-file NOTES.md`,
substituting the actual version and notes file.
