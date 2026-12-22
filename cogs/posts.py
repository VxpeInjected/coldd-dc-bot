"""Posts the cards kept in posts/ once, and edits them when their files change.

Each post is a folder: posts/<name>/post.json holds {"channel_id": ...}, design.json holds the card (same
"blocks" format as /embed) and its images sit beside it. Pushing a new folder posts it after the bot's
auto-update; pushing a change edits the same message. Raising "resend" in post.json deletes the old message and
sends a new one. Removing a folder leaves the message alone.
"""
import asyncio
import hashlib
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import discord
from discord.ext import commands

from bot_config import load_embed_color as loadEmbedColor
from cogs.embeds import FILE_TYPES, OPEN_APP_ID, DesignError, card_files, card_layout, parse_card


logger = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parent.parent
POSTS_DIR = ROOT / "posts"
STATE_FILE = ROOT / ".posted_embeds.json"


def load_post(folder: Path, defaultColor: int) -> tuple[int, dict, str, int]:
    settings = json.loads((folder / "post.json").read_text(encoding="utf-8"))
    channelId, resend = settings.get("channel_id"), settings.get("resend", 0)
    if type(channelId) is not int or channelId <= 0:
        raise DesignError("post.json needs a channel_id.")
    if type(resend) is not int:
        raise DesignError("resend must be a whole number.")
    design = (folder / "design.json").read_bytes()
    images = {
        path.name: path.read_bytes() for path in sorted(folder.iterdir())
        if re.fullmatch(r"[a-z0-9_-]{1,60}\.(" + "|".join(FILE_TYPES) + ")", path.name)
    }
    data = json.loads(design.decode("utf-8-sig"))
    if not isinstance(data, dict) or "blocks" not in data:
        raise DesignError("design.json needs blocks.")
    card = parse_card(data, images, defaultColor)
    digest = hashlib.sha256(design)
    for name, content in card["images"].items():
        digest.update(name.encode() + b"\0" + hashlib.sha256(content).digest())
    return channelId, card, digest.hexdigest(), resend


class PostsCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.task: asyncio.Task | None = None

    async def cog_load(self) -> None:
        self.task = asyncio.create_task(self.run())

    async def cog_unload(self) -> None:
        if self.task:
            self.task.cancel()

    async def run(self) -> None:
        await self.bot.wait_until_ready()
        if not POSTS_DIR.is_dir():
            return
        try:
            state = json.loads(STATE_FILE.read_text(encoding="utf-8")) if STATE_FILE.exists() else {}
        except (OSError, ValueError):
            # Without the list of sent posts, sending again could post everything twice.
            logger.error("%s can't be read, so no posts were sent", STATE_FILE.name)
            return
        for folder in sorted(POSTS_DIR.iterdir()):
            if not folder.is_dir():
                continue
            try:
                result = await self.sync(folder, state)
            except (DesignError, OSError, ValueError, AttributeError, discord.HTTPException) as error:
                logger.exception("Could not post %s", folder.name)
                result = f"failed: {error}"
            print(f"[POSTS] {folder.name}: {result}", flush=True)

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction) -> None:
        if interaction.type is not discord.InteractionType.component:
            return
        if (interaction.data or {}).get("custom_id") != OPEN_APP_ID:
            return
        try:
            await interaction.response.launch_activity()
        except discord.HTTPException as error:
            logger.warning("Could not open the app: %s", error)
            try:
                await interaction.response.send_message(
                    "This could not open right now. Please try again in a moment.", ephemeral=True)
            except discord.HTTPException:
                pass

    def save(self, state: dict) -> None:
        temp = STATE_FILE.with_name(STATE_FILE.name + ".tmp-update")
        temp.write_text(json.dumps(state, indent=1), encoding="utf-8")
        temp.replace(STATE_FILE)

    async def sync(self, folder: Path, state: dict) -> str:
        channelId, card, digest, resend = load_post(folder, loadEmbedColor())
        known = state.get(folder.name) or {}
        if known.get("channel_id") != channelId:
            known = {}
        replacing = bool(known.get("message_id")) and known.get("resend", 0) != resend
        if known.get("message_id") and known.get("hash") == digest and not replacing:
            return "already posted"
        channel = self.bot.get_channel(channelId) or await self.bot.fetch_channel(channelId)
        nobody = discord.AllowedMentions.none()

        messageId = known.get("message_id")
        if replacing:
            try:
                await channel.get_partial_message(messageId).delete()
            except discord.NotFound:
                pass
            messageId, known = None, {}
        if not messageId and known.get("started"):
            # The bot stopped between sending and saving: find that message instead of sending a second one.
            since = datetime.fromtimestamp(known["started"], timezone.utc) - timedelta(seconds=30)
            async for message in channel.history(after=since, limit=100):
                if message.author.id == self.bot.user.id and message.flags.components_v2:
                    messageId = message.id
                    break
        if messageId:
            try:
                await channel.get_partial_message(messageId).edit(
                    attachments=card_files(card), view=card_layout(card), allowed_mentions=nobody)
            except discord.NotFound:
                messageId = None
        result, sent = "updated", "resent" if replacing else "posted"
        if not messageId:
            state[folder.name] = {"channel_id": channelId, "started": datetime.now(timezone.utc).timestamp()}
            self.save(state)
            try:
                message = await channel.send(view=card_layout(card), files=card_files(card), allowed_mentions=nobody)
            except (discord.Forbidden, discord.NotFound):
                del state[folder.name]
                self.save(state)
                raise
            messageId, result = message.id, sent
        state[folder.name] = {"channel_id": channelId, "message_id": messageId, "hash": digest, "resend": resend}
        self.save(state)
        return result


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(PostsCog(bot))
