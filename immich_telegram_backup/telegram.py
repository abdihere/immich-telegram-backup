"""The channel, through Telethon with a bot token (MTProto allows 2 GB files)."""
import asyncio
import json
import logging

from . import BackupError

log = logging.getLogger(__name__)

RETRIES = 6  # waits of 15 s, 30 s, ... 8 min: about 16 minutes in all


class Telegram:
    """One connection for a whole run. Use as `async with Telegram(config) as tg:`.
    The service and one-off commands use separate sessions, so they can run at the same time."""

    def __init__(self, config, session="telegram.session"):
        config.require_telegram()
        self.config = config
        self.session_file = config.state / session
        self.channel_file = config.state / "channel.json"
        self.client = self.chat = None

    async def __aenter__(self):
        from telethon import TelegramClient
        from telethon.sessions import StringSession
        session = self.session_file.read_text() if self.session_file.exists() else ""
        self.client = TelegramClient(
            StringSession(session), self.config.api_id, self.config.api_hash,
            proxy=self.config.proxy, flood_sleep_threshold=24 * 3600)
        await self._retry(lambda: self.client.start(bot_token=self.config.bot_token), "connecting")
        self.client.parse_mode = None  # plain text: file names may contain * or _
        if not session:
            self.session_file.touch(mode=0o600)
            self.session_file.write_text(self.client.session.save())
        self.chat = await self._channel()
        return self

    async def __aexit__(self, *exc):
        await self.client.disconnect()

    async def _retry(self, operation, what):
        from telethon import errors
        for attempt in range(RETRIES):
            try:
                return await operation()
            except (OSError, asyncio.TimeoutError, errors.ServerError, errors.RPCError) as e:
                if isinstance(e, errors.RPCError) and not isinstance(e, errors.ServerError):
                    raise
                if attempt == RETRIES - 1:
                    raise BackupError(f"Telegram unreachable while {what}: {e or type(e).__name__}") from e
                delay = 15 * 2**attempt
                log.warning("Telegram: %s while %s; retrying in %d s", e or type(e).__name__, what, delay)
                await asyncio.sleep(delay)

    async def _channel(self, wait=600):
        """Telegram tells a bot a private channel's access hash only in an update from that
        channel, so on a new machine wait for a post there, then remember the hash."""
        from telethon import events, utils
        from telethon.tl.types import InputPeerChannel
        channel_id, _ = utils.resolve_id(self.config.chat_id)
        if self.channel_file.exists():
            saved = json.loads(self.channel_file.read_text())
            if saved.get("id") == channel_id:
                return InputPeerChannel(channel_id, saved["access_hash"])
        try:
            peer = await self.client.get_input_entity(self.config.chat_id)
        except ValueError:
            seen = asyncio.get_running_loop().create_future()

            async def on_update(update):
                if not seen.done():
                    try:
                        seen.set_result(await self.client.get_input_entity(self.config.chat_id))
                    except ValueError:
                        pass

            self.client.add_event_handler(on_update, events.Raw)
            log.warning("The bot does not know channel %s yet. Post any message in it now "
                        "(waiting %d minutes).", self.config.chat_id, wait // 60)
            try:
                peer = await asyncio.wait_for(seen, wait)
            except asyncio.TimeoutError:
                raise BackupError("no post from the channel arrived: check TG_CHAT_ID and that "
                                  "the bot is an administrator there") from None
            finally:
                self.client.remove_event_handler(on_update)
            log.info("Channel found")
        self.channel_file.touch(mode=0o600)
        self.channel_file.write_text(json.dumps({"id": channel_id, "access_hash": peer.access_hash}))
        return peer

    async def upload(self, path, name, caption="", progress=None):
        from telethon.tl.types import DocumentAttributeFilename

        async def send():
            return await self.client.send_file(
                self.chat, str(path), caption=caption, force_document=True, silent=True,
                attributes=[DocumentAttributeFilename(name)], progress_callback=progress)
        msg = await self._retry(send, f"uploading {name}")
        return msg.id

    async def download(self, msg_id, path):
        msg = await self._retry(lambda: self.client.get_messages(self.chat, ids=msg_id), "downloading")
        if not msg or not msg.file:
            raise BackupError(f"message {msg_id} is missing from the channel")
        await self._retry(lambda: self.client.download_media(msg, file=str(path)), "downloading")

    async def sizes(self, msg_ids):
        """{message id: file size} for the messages that still exist."""
        out = {}
        for i in range(0, len(msg_ids), 100):
            batch = msg_ids[i:i + 100]
            msgs = await self._retry(lambda: self.client.get_messages(self.chat, ids=batch), "checking")
            out.update({m.id: m.file.size for m in msgs if m and m.file})
        return out

    async def pinned(self):
        from telethon.tl.functions.channels import GetFullChannelRequest
        full = await self._retry(lambda: self.client(GetFullChannelRequest(self.chat)), "reading the pin")
        return full.full_chat.pinned_msg_id

    async def pin(self, msg_id):
        await self._retry(lambda: self.client.pin_message(self.chat, msg_id, notify=False), "pinning")

    async def send(self, peer, text):
        await self._retry(lambda: self.client.send_message(peer, text, link_preview=False), "sending a message")

    async def delete(self, msg_ids):
        await self._retry(lambda: self.client.delete_messages(self.chat, list(msg_ids)), "deleting")
