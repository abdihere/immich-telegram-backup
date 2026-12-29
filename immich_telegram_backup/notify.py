"""Notifications: a direct message from the bot to its owner, and Immich's notification bell.

A bot may only message someone who has written to it, and it needs that person's access hash,
which Telegram sends only with their messages. So the hash is saved (state/owner.json) when the
owner first writes to the bot, typically /start.
"""
import json
import logging
import time

from . import BackupError

log = logging.getLogger(__name__)

LEVELS = ("info", "success", "warning", "error")
ICONS = {"info": "ℹ️", "success": "✅", "warning": "⚠️", "error": "❌"}


def save_owner(state, user_id, access_hash):
    path = state / "owner.json"
    path.touch(mode=0o600)
    path.write_text(json.dumps({"id": user_id, "access_hash": access_hash}))


def owner_peer(config):
    """The owner as an input peer, or None if they have not written to the bot yet."""
    from telethon.tl.types import InputPeerUser
    try:
        saved = json.loads((config.state / "owner.json").read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    if saved.get("id") != config.owner_id:
        return None
    return InputPeerUser(saved["id"], saved["access_hash"])


class Notifier:
    def __init__(self, config, tg=None, immich=None, repeat_after=0):
        """repeat_after: seconds during which the same warning or error is not sent again."""
        self.config, self.tg, self.immich = config, tg, immich
        self.repeat_after = repeat_after
        self.immich_user = None
        self.warned = set()
        self.sent = {}  # (level, title, text) -> time

    def _warn_once(self, key, message, *args):
        if key not in self.warned:
            self.warned.add(key)
            log.warning(message, *args)

    async def send(self, level, title, text=""):
        assert level in LEVELS
        key = (level, title, text)
        if self.repeat_after and level in ("warning", "error"):
            if time.monotonic() - self.sent.get(key, -1e12) < self.repeat_after:
                log.info("Not repeating notification: %s", title)
                return
            self.sent[key] = time.monotonic()
        log.log(logging.ERROR if level == "error" else logging.WARNING if level == "warning" else logging.INFO,
                "Notification: %s%s", title, f": {text}" if text else "")
        await self._telegram(level, title, text)
        await self._immich(level, title, text)

    async def _telegram(self, level, title, text):
        if not (self.tg and self.config.owner_id and self.config.notify_telegram):
            return
        peer = owner_peer(self.config)
        if peer is None:
            self._warn_once("no-owner", "The bot cannot message you yet: send it /start in Telegram")
            return
        try:
            await self.tg.send(peer, f"{ICONS[level]} {title}" + (f"\n\n{text}" if text else ""))
        except Exception as e:  # a notification must never break a backup
            self._warn_once("tg-" + type(e).__name__, "Telegram notification failed: %s", e)

    async def _immich(self, level, title, text):
        if not (self.immich and self.config.immich_api_key and self.config.notify_immich):
            return
        try:
            if self.immich_user is None:
                self.immich_user = (await self.immich.call("GET", "/users/me"))["id"]
            await self.immich.call("POST", "/admin/notifications", {
                "userId": self.immich_user, "level": level, "title": title,
                "description": text or None,
                "type": "BackupFailed" if level == "error" else "Custom"})
        except BackupError as e:
            self._warn_once("immich", "Immich notification failed (the API key needs the permissions "
                            "user.read and notification.create): %s", e)
