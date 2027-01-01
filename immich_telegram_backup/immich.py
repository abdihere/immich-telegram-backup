"""Immich's HTTP API. Backups need job.create, maintenance and queue.read. Heal adds asset.read."""
import asyncio
import base64
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request

from . import BackupError

log = logging.getLogger(__name__)


class Immich:
    def __init__(self, url, api_key, poll=5.0):
        self.url, self.api_key, self.poll = url.rstrip("/"), api_key, poll

    def _request(self, method, path, body=None):
        req = urllib.request.Request(
            self.url + "/api" + path, method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"x-api-key": self.api_key, "Accept": "application/json",
                     **({"Content-Type": "application/json"} if body is not None else {})})
        # Immich is local: never send its API key through a proxy from the environment
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=30) as r:
                data = r.read()
        except urllib.error.HTTPError as e:
            with e:
                detail = e.read().decode(errors="replace")[:300]
            try:
                detail = json.loads(detail).get("message") or detail
            except (ValueError, AttributeError):
                pass
            if e.code in (401, 403):
                raise BackupError(f"Immich refused the API key for {method} /api{path} ({e.code}: "
                                  f"{detail})") from None
            raise BackupError(f"Immich answered {e.code} to {method} /api{path}: {detail}") from None
        except (urllib.error.URLError, OSError) as e:
            raise BackupError(f"Immich is not reachable at {self.url}: {getattr(e, 'reason', e)}") from None
        try:
            return json.loads(data) if data else None
        except ValueError as e:
            raise BackupError(f"invalid JSON from Immich for {method} /api{path}") from e

    async def call(self, method, path, body=None):
        return await asyncio.to_thread(self._request, method, path, body)

    async def ping(self):
        await self.call("GET", "/server/ping")

    async def dumps(self):
        return {b["filename"] for b in (await self.call("GET", "/admin/database-backups"))["backups"]}

    async def integrity_reports(self):
        """Read all three reports, without starting a scan or clearing any items."""
        for kind in ("untracked_file", "missing_file", "checksum_mismatch"):
            query = {"type": kind, "limit": 500}
            seen = set()
            while True:
                page = await self.call("GET", "/admin/integrity/report?" + urllib.parse.urlencode(query))
                if not isinstance(page, dict) or not isinstance(page.get("items"), list):
                    raise BackupError("invalid integrity report from Immich")
                for item in page["items"]:
                    if not isinstance(item, dict) or item.get("type") != kind or not isinstance(item.get("path"), str):
                        raise BackupError("invalid integrity report item from Immich")
                    yield kind, item["path"]
                cursor = page.get("nextCursor")
                if not cursor:
                    break
                if not isinstance(cursor, str) or cursor in seen:
                    raise BackupError("invalid integrity report cursor from Immich")
                seen.add(cursor)
                query["cursor"] = cursor

    async def asset_sha1(self, path):
        """Reports contain paths, not checksums. Only trust a unique, current internal asset."""
        response = await self.call("POST", "/search/metadata", {
            "filter": {"originalPath": {"eq": path}}, "size": 2})
        try:
            assets = response["assets"]
            items = assets["items"]
            if len(items) != 1 or assets.get("nextCursor"):
                return None
            asset = items[0]
            if (asset["originalPath"] != path or asset["libraryId"] is not None
                    or asset["isTrashed"] or asset.get("isExternal")):
                return None
            digest = base64.b64decode(asset["checksum"], validate=True)
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            raise BackupError(f"invalid asset metadata from Immich for {path!r}") from e
        if len(digest) != 20:
            raise BackupError(f"expected a SHA-1 checksum from Immich for {path!r}")
        return digest.hex()

    async def make_dump(self, timeout):
        """Have Immich dump its database. Returns the new dump's file name, which is in
        UPLOAD_LOCATION/backups."""
        before = await self.dumps()
        failed = (await self.call("GET", "/queues/backupDatabase"))["statistics"]["failed"]
        await self.call("POST", "/jobs", {"name": "backup-database"})
        log.info("Waiting for Immich to dump its database")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            await asyncio.sleep(self.poll)
            stats = (await self.call("GET", "/queues/backupDatabase"))["statistics"]
            new = await self.dumps() - before
            if new and not stats["active"] and not stats["waiting"]:
                return max(new)
            if stats["failed"] > failed:
                raise BackupError("Immich's database dump failed; see the Immich server log")
        raise BackupError(f"Immich did not finish its database dump within {timeout} s")
