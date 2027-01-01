"""A fake channel and a fake Immich server for the tests."""
import asyncio
import inspect
import json
import os
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from immich_telegram_backup import BackupError


class FakeTelegram:
    """Stores each message as a file. fail_after=n lets n more uploads succeed, then fails."""

    def __init__(self, root):
        self.root, self.last, self.pin_id, self.fail_after = root, 0, None, None
        self.sent = 0       # bytes uploaded
        self.names = {}     # message id -> (file name, caption)
        self.messages = []  # (peer, text) sent with send()
        root.mkdir()

    async def upload(self, path, name, caption="", progress=None):
        if self.fail_after is not None:
            if self.fail_after == 0:
                raise BackupError("Telegram unreachable while uploading: network down")
            self.fail_after -= 1
        self.last += 1
        shutil.copy(path, self.root / str(self.last))
        size = Path(path).stat().st_size
        self.sent += size
        msg_id = self.last
        self.names[msg_id] = (name, caption)
        await asyncio.sleep(0)  # let other uploads run, like a real network would
        if progress:
            r = progress(size, size)
            if inspect.isawaitable(r):
                await r
        return msg_id

    async def download(self, msg_id, path):
        if not (self.root / str(msg_id)).exists():
            raise BackupError(f"message {msg_id} is missing from the channel")
        shutil.copy(self.root / str(msg_id), path)

    async def sizes(self, ids):
        return {i: (self.root / str(i)).stat().st_size for i in ids if (self.root / str(i)).exists()}

    async def pinned(self):
        return self.pin_id

    async def pin(self, msg_id):
        self.pin_id = msg_id

    async def send(self, peer, text):
        self.messages.append((peer, text))

    async def delete(self, ids):
        for i in ids:
            (self.root / str(i)).unlink(missing_ok=True)

    def contents(self):
        return b"".join(p.read_bytes() for p in self.root.iterdir())


class FakeImmich:
    """Answers the few API calls the backup makes. A dump job writes a new dump file into
    library/backups, like Immich does."""

    def __init__(self, library, api_key="secret"):
        self.library, self.api_key = library, api_key
        self.dump_count, self.fail_dumps, self.requests = 0, False, []
        self.down, self.notifications = False, []
        self.reports, self.assets = {}, []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, code, body=None):
                data = b"" if body is None else json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def handle_any(self, method):
                fake.requests.append((method, self.path))
                if fake.down:
                    return self.reply(503, {"message": "starting"})
                if self.path == "/api/server/ping":
                    return self.reply(200, {"res": "pong"})
                if self.headers.get("x-api-key") != fake.api_key:
                    return self.reply(401, {"message": "Invalid API key"})
                backups = fake.library / "backups"
                if method == "GET" and self.path == "/api/admin/database-backups":
                    names = sorted(p.name for p in backups.glob("*.sql.gz")) if backups.is_dir() else []
                    return self.reply(200, {"backups": [{"filename": n, "filesize": 1, "timezone": "UTC"}
                                                        for n in names]})
                if method == "GET" and self.path == "/api/queues/backupDatabase":
                    stats = dict.fromkeys(("active", "completed", "delayed", "waiting", "paused"), 0)
                    stats["failed"] = fake.dump_count if fake.fail_dumps else 0
                    return self.reply(200, {"name": "backupDatabase", "isPaused": False, "statistics": stats})
                if method == "GET" and self.path == "/api/users/me":
                    return self.reply(200, {"id": "user-1", "name": "Admin"})
                if method == "GET" and self.path.startswith("/api/admin/integrity/report?"):
                    params = parse_qs(urlsplit(self.path).query)
                    kind = params["type"][0]
                    paths = fake.reports.get(kind, [])
                    offset = int(params.get("cursor", ["0"])[0])
                    # Deliberately paginate every item.
                    result = {"items": [{"type": kind, "path": p, "id": str(offset)}
                                        for p in paths[offset:offset + 1]]}
                    if offset + 1 < len(paths):
                        result["nextCursor"] = str(offset + 1)
                    return self.reply(200, result)
                if method == "POST" and self.path == "/api/search/metadata":
                    body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                    path = body["filter"]["originalPath"]["eq"]
                    items = [asset for asset in fake.assets if asset["originalPath"] == path]
                    return self.reply(200, {"assets": {"items": items[:body["size"]], "nextCursor": None}})
                if method == "POST" and self.path == "/api/admin/notifications":
                    length = int(self.headers.get("Content-Length", 0))
                    fake.notifications.append(json.loads(self.rfile.read(length)))
                    return self.reply(201, {"id": "n1"})
                if method == "POST" and self.path == "/api/jobs":
                    length = int(self.headers.get("Content-Length", 0))
                    body = json.loads(self.rfile.read(length))
                    assert body == {"name": "backup-database"}, body
                    fake.dump_count += 1
                    if not fake.fail_dumps:
                        backups.mkdir(parents=True, exist_ok=True)
                        name = f"immich-db-backup-2026010{fake.dump_count}T000000-v4.0.1-pg14.sql.gz"
                        (backups / name).write_bytes(b"dump %d " % fake.dump_count + os.urandom(2000))
                    return self.reply(204)
                return self.reply(404, {"message": "not found"})

            def do_GET(self):
                self.handle_any("GET")

            def do_POST(self):
                self.handle_any("POST")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
