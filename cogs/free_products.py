"""Keeps one forum post per free product on coldd.dev.

The post's title is the product's name, its message holds the thumbnail and the product file, and its tag is the
product's category. coldd.dev is asked every few minutes: a new free product gets a post, a product whose name,
thumbnail, file or category changed gets its post updated. A post that staff delete is not made again, and a
product that stops being free keeps its post.

The forum gets a tag for every category on coldd.dev; making tags needs Manage Channels.
"""
import asyncio
import io
import json
import logging
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
import discord
from discord.ext import commands, tasks

from bot_config import load_bot_config as loadBotConfig


logger = logging.getLogger(__name__)
STATE_FILE = Path(__file__).resolve().parent.parent / ".free_products.json"
IMAGE_TYPES = ("png", "jpg", "jpeg", "gif", "webp")
MAX_TAGS = 20


class FreeProductsCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        config = loadBotConfig().get("free_products") or {}
        self.channelId = int(config["channel_id"])
        self.pause = 3
        self.lastReport = ""
        self.session: aiohttp.ClientSession | None = None
        self.sweep.change_interval(minutes=max(1, int(config.get("check_minutes") or 5)))

    async def cog_load(self) -> None:
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120))
        self.sweep.start()

    async def cog_unload(self) -> None:
        self.sweep.cancel()
        if self.session:
            await self.session.close()

    @tasks.loop(minutes=5)
    async def sweep(self) -> None:
        feed = self.bot.get_cog("ColddFeed")
        for _ in range(30):
            if feed is None or feed.active:
                break
            await asyncio.sleep(2)
        if feed is None or not feed.active:
            return
        try:
            report = await self.run(feed)
        except Exception as error:
            logger.exception("Free products check failed")
            report = f"failed: {type(error).__name__}: {error}"
        if report != self.lastReport:
            self.lastReport = report
            print(f"[FREE PRODUCTS] {report}", flush=True)
            try:
                await feed.post({"bot": "free_products", "report": report})
            except Exception:
                logger.warning("Could not send the free products report", exc_info=True)

    @sweep.before_loop
    async def before_sweep(self) -> None:
        await self.bot.wait_until_ready()

    def save(self, state: dict) -> None:
        temp = STATE_FILE.with_name(STATE_FILE.name + ".tmp-update")
        temp.write_text(json.dumps(state, indent=1), encoding="utf-8")
        temp.replace(STATE_FILE)

    async def run(self, feed) -> str:
        status, data = await feed.post({"bot": "free_products"})
        products = data.get("products")
        if status != 200 or not isinstance(products, list):
            return f"coldd.dev answered {status}"
        state = json.loads(STATE_FILE.read_text(encoding="utf-8")) if STATE_FILE.exists() else {}
        forum = self.bot.get_channel(self.channelId) or await self.bot.fetch_channel(self.channelId)
        if not isinstance(forum, discord.ForumChannel):
            return "the channel is not a forum"

        tags, notes = await self.category_tags(forum, data.get("categories") or [])
        counts = {"posted": 0, "updated": 0}
        existing = None
        for product in products:
            known = state.get(product["id"])
            tag = tags.get(product["category"].casefold())
            tagId = tag.id if tag else None
            if known and (known.get("gone") or (known["version"] == product["version"] and known.get("tag") == tagId)):
                continue
            try:
                if not known:
                    if existing is None:
                        existing = await self.own_posts(forum, state)
                    thread = existing.pop(product["title"][:100], None)
                    if thread:
                        known = {"thread_id": thread.id, "version": ""}
                if known:
                    result = await self.update(product, known, tag)
                else:
                    known, result = await self.create(forum, product, tag), "posted"
            except (discord.HTTPException, aiohttp.ClientError, asyncio.TimeoutError, ValueError) as error:
                logger.exception("Could not post free product %s", product["title"])
                notes.append(f"{product['title']}: {error}")
                if isinstance(error, discord.Forbidden):
                    break
                continue
            state[product["id"]] = known
            self.save(state)
            if result in counts:
                counts[result] += 1
            await asyncio.sleep(self.pause)
        live = sum(1 for product in products if state.get(product["id"]) and not state[product["id"]].get("gone"))
        tagged = sum(1 for product in products if (state.get(product["id"]) or {}).get("tag"))
        text = f"{live} of {len(products)} free products have a post, {tagged} tagged"
        text += "".join(f", {number} {name} now" for name, number in counts.items() if number)
        return text + ("; " + "; ".join(notes[:4]) if notes else "")

    async def category_tags(self, forum: discord.ForumChannel, categories: list[str]) -> tuple[dict, list[str]]:
        tags = {tag.name.casefold(): tag for tag in forum.available_tags}
        for category in categories:
            name = category[:20]
            if name.casefold() not in tags:
                if len(tags) >= MAX_TAGS:
                    return tags, ["the forum has no room for more tags"]
                try:
                    tags[name.casefold()] = await forum.create_tag(name=name)
                except discord.Forbidden:
                    return tags, ["I need Manage Channels in the forum to make the category tags"]
            tags[category.casefold()] = tags[name.casefold()]
        return tags, []

    async def own_posts(self, forum: discord.ForumChannel, state: dict) -> dict[str, discord.Thread]:
        """Posts this bot already made that the saved list doesn't know, so losing the list can't double them."""
        used = {entry.get("thread_id") for entry in state.values()}
        found = {}
        for thread in await forum.guild.active_threads():
            if thread.parent_id == forum.id and thread.owner_id == self.bot.user.id and thread.id not in used:
                found[thread.name] = thread
        async for thread in forum.archived_threads(limit=None):
            if thread.owner_id == self.bot.user.id and thread.id not in used:
                found[thread.name] = thread
        return found

    async def download(self, url: str, limit: int) -> bytes | None:
        """The file, or None when it is over Discord's upload limit."""
        async with self.session.get(url) as response:
            if response.status != 200:
                raise ValueError(f"download answered {response.status}")
            if (response.content_length or 0) > limit:
                return None
            content = await response.read()
        if not content:
            raise ValueError("the download was empty")
        return content if len(content) <= limit else None

    async def message(self, product: dict, limit: int) -> tuple[str | None, list[discord.File]]:
        extension = urlsplit(product["image"]).path.rsplit(".", 1)[-1].lower()
        if extension not in IMAGE_TYPES:
            raise ValueError("the thumbnail is not a picture")
        image = await self.download(product["image"], limit)
        content = await self.download(product["file"], limit)
        files = []
        if image:
            files.append(discord.File(io.BytesIO(image), filename=f"thumbnail.{extension}"))
        if content:
            files.append(discord.File(io.BytesIO(content), filename=product["file_name"]))
            return None, files
        return f"This file is too big for Discord. Download it here: {product['page']}", files

    async def create(self, forum: discord.ForumChannel, product: dict, tag: discord.ForumTag | None) -> dict:
        text, files = await self.message(product, forum.guild.filesize_limit)
        made = await forum.create_thread(
            name=product["title"][:100], content=text, files=files, applied_tags=[tag] if tag else [],
            auto_archive_duration=10080, allowed_mentions=discord.AllowedMentions.none())
        return {"thread_id": made.thread.id, "version": product["version"], "tag": tag.id if tag else None}

    async def update(self, product: dict, known: dict, tag: discord.ForumTag | None) -> str:
        entry = {"thread_id": known["thread_id"], "version": product["version"], "tag": tag.id if tag else None}
        try:
            thread = await self.bot.fetch_channel(known["thread_id"])
            changes = {"archived": False, "name": product["title"][:100]}
            if tag:
                changes["applied_tags"] = [tag]
            await thread.edit(**changes)
            if known["version"] != product["version"]:
                text, files = await self.message(product, thread.guild.filesize_limit)
                await thread.get_partial_message(thread.id).edit(content=text, attachments=files)
        except discord.NotFound:
            entry["gone"] = True
            known.clear()
            known.update(entry)
            return "gone"
        known.clear()
        known.update(entry)
        return "updated"


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(FreeProductsCog(bot))
