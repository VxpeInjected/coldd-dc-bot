"""/embed: build an embed (typed in a form, or from a design file), preview it privately, then send it.
"Edit embed" (right click a message > Apps) changes one the bot already sent.

A design file is a .json (one classic embed) or a .zip holding design.json and its images. A design with
"blocks" is sent as a card: images, text, divider lines and link buttons in any order. A sent card is changed
with /embed design:<new file> replace:<message link>."""
import io
import json
import logging
import re
import zipfile
from urllib.parse import urlsplit, unquote

import discord
from discord import app_commands as appCommands
from discord.ext import commands

from bot_config import (
    load_bot_config as loadBotConfig,
    load_embed_color as loadEmbedColor,
)


# A card button with "app": true opens the bot's Discord Activity (the reviews page) instead of a link.
OPEN_APP_ID = "coldd:open_app"
logger = logging.getLogger(__name__)

NO = "<:XXsmallBoldIcon:1572022926251925545>"
MAX_DESIGN_BYTES = 64 * 1024
MAX_ZIP_FILES = 11
MAX_IMAGE_BYTES = 10 * 1024 * 1024
IMAGE_TYPES = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}
FILE_TYPES = ("png", "jpg", "jpeg", "gif", "webp")
MESSAGE_LINK = re.compile(r"https://(?:\w+\.)?discord\.com/channels/(\d+)/(\d+)/(\d+)/?")
DISCORD_FILE_HOSTS = {"cdn.discordapp.com", "media.discordapp.net"}


class DesignError(ValueError):
    """A problem the person using the command can fix."""


def load_authorized_user_ids() -> set[int]:
    configuredIds = loadBotConfig().get("embeds", {}).get("authorized_user_ids")
    if not isinstance(configuredIds, list) or not all(
        type(userId) is int and userId > 0 for userId in configuredIds
    ):
        raise ValueError("config.json 'embeds.authorized_user_ids' must be a list of user IDs")
    return set(configuredIds)


def _text(value, name: str, limit: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise DesignError(f"{name} must be text.")
    value = value.strip()
    if len(value) > limit:
        raise DesignError(f"{name} is too long ({len(value)} of {limit} characters).")
    return value


def _link(value, name: str) -> str:
    value = _text(value, name, 512)
    if not value:
        return ""
    if "://" not in value:
        value = "https://" + value
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or "." not in parts.netloc or re.search(r"\s", value):
        raise DesignError(f"{name} is not a valid web address.")
    return value


def parse_design(data, defaultColor: int) -> dict:
    if not isinstance(data, dict):
        raise DesignError("The design file must hold one embed.")
    color = _text(data.get("color"), "Colour", 7)
    if color and not re.fullmatch(r"#?[0-9a-fA-F]{6}", color):
        raise DesignError("Colour must look like #A30000.")
    design = {
        "title": _text(data.get("title"), "Title", 256),
        "text": _text(data.get("text"), "Text", 4000),
        "link": _link(data.get("link"), "Link"),
        "button": _text(data.get("button"), "Button text", 80),
        "image": _link(data.get("image"), "Image"),
        "footer": _text(data.get("footer"), "Footer", 2048),
        "color": int(color.lstrip("#"), 16) if color else defaultColor,
        "fields": [],
    }
    fields = data.get("fields") or []
    if not isinstance(fields, list) or len(fields) > 25:
        raise DesignError("Fields must be a list of up to 25.")
    for field in fields:
        if not isinstance(field, dict):
            raise DesignError("Each field needs a name and a value.")
        name = _text(field.get("name"), "Field name", 256)
        value = _text(field.get("value"), "Field value", 1024)
        if not name or not value:
            raise DesignError("Each field needs a name and a value.")
        design["fields"].append((name, value, field.get("inline") is True))
    if design["button"] and not design["link"]:
        raise DesignError("A button needs a link.")
    total = len(design["title"]) + len(design["text"]) + len(design["footer"])
    total += sum(len(name) + len(value) for name, value, _ in design["fields"])
    if total > 6000:
        raise DesignError("The embed is too long (6,000 characters in total).")
    return design


def read_zip(raw: bytes) -> tuple[bytes, dict[str, bytes]]:
    """design.json and the images beside it. Sizes are checked while reading, so a zip bomb can't fill the memory."""
    text, images, total = None, {}, 0
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            entries = [entry for entry in archive.infolist() if not entry.is_dir()]
            if len(entries) > MAX_ZIP_FILES:
                raise DesignError("The zip holds too many files (design.json and up to 10 images).")
            for entry in entries:
                name = entry.filename
                isDesign = name == "design.json"
                if not isDesign and not re.fullmatch(r"[a-z0-9_-]{1,60}\.(" + "|".join(FILE_TYPES) + ")", name):
                    raise DesignError("The zip may only hold design.json and images with simple lower-case names.")
                limit = MAX_DESIGN_BYTES if isDesign else MAX_IMAGE_BYTES - total
                with archive.open(entry) as handle:
                    content = handle.read(limit + 1)
                if len(content) > limit:
                    raise DesignError("The files in the zip are too big (10 MB in total).")
                if isDesign:
                    text = content
                else:
                    images[name] = content
                    total += len(content)
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, EOFError, OSError):
        raise DesignError("I couldn't read that zip file.") from None
    if text is None:
        raise DesignError("The zip has no design.json.")
    return text, images


def parse_card(data: dict, images: dict[str, bytes], defaultColor: int) -> dict:
    color = _text(data.get("color"), "Colour", 7)
    if color and not re.fullmatch(r"#?[0-9a-fA-F]{6}", color):
        raise DesignError("Colour must look like #A30000.")
    blocks = data["blocks"]
    if not isinstance(blocks, list) or not 1 <= len(blocks) <= 25:
        raise DesignError("A card needs 1 to 25 blocks.")
    card = {"blocks": [], "color": int(color.lstrip("#"), 16) if color else defaultColor}
    used, letters = set(), 0
    for block in blocks:
        if not isinstance(block, dict):
            raise DesignError("Each block must be an image, text, a line or buttons.")
        if "text" in block:
            text = _text(block["text"], "Text", 3900)
            if not text:
                raise DesignError("A text block is empty.")
            letters += len(text)
            card["blocks"].append(("text", text))
        elif "image" in block:
            name = _text(block["image"], "Image", 512)
            if "://" in name:
                source = _link(name, "Image")
            elif name in images:
                source = f"attachment://{name}"
                used.add(name)
            else:
                raise DesignError(f"The image {name or '(no name)'} is not in the zip.")
            card["blocks"].append(("image", source, _text(block.get("alt"), "Image description", 256)))
        elif block.get("line") is True:
            card["blocks"].append(("line",))
        elif "buttons" in block:
            buttons = block["buttons"]
            if not isinstance(buttons, list) or not 1 <= len(buttons) <= 5:
                raise DesignError("A row holds 1 to 5 buttons.")
            row = []
            for button in buttons:
                if not isinstance(button, dict):
                    raise DesignError("Each button needs a label and a link.")
                label = _text(button.get("label"), "Button text", 80)
                if button.get("app") is True:
                    link = OPEN_APP_ID
                else:
                    link = _link(button.get("link"), "Link")
                if not label or not link:
                    raise DesignError("Each button needs a label and a link.")
                row.append((label, link))
            card["blocks"].append(("buttons", row))
        else:
            raise DesignError("Each block must be an image, text, a line or buttons.")
    if letters > 3900:
        raise DesignError(f"The card has too much text ({letters} of 3900 characters).")
    card["images"] = {name: images[name] for name in images if name in used}
    return card


def card_button(label: str, link: str) -> discord.ui.Button:
    if link == OPEN_APP_ID:
        return discord.ui.Button(label=label, style=discord.ButtonStyle.danger, custom_id=OPEN_APP_ID)
    return discord.ui.Button(label=label, url=link)


def build_container(card: dict) -> discord.ui.Container:
    items = []
    for kind, *value in card["blocks"]:
        if kind == "text":
            items.append(discord.ui.TextDisplay(content=value[0]))
        elif kind == "image":
            items.append(discord.ui.MediaGallery(
                discord.MediaGalleryItem(media=value[0], description=value[1] or None)))
        elif kind == "line":
            items.append(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
        else:
            items.append(discord.ui.ActionRow(
                *(card_button(label, link) for label, link in value[0])))
    return discord.ui.Container(*items, accent_colour=discord.Colour(card["color"]))


def card_layout(card: dict) -> discord.ui.LayoutView:
    layout = discord.ui.LayoutView(timeout=None)
    layout.add_item(build_container(card))
    return layout


def card_files(card: dict) -> list[discord.File]:
    return [discord.File(io.BytesIO(content), filename=name) for name, content in card["images"].items()]


def note_layout(text: str) -> discord.ui.LayoutView:
    layout = discord.ui.LayoutView(timeout=None)
    layout.add_item(discord.ui.TextDisplay(content=text))
    return layout


def build_embed(design: dict, imageUrl: str | None = None) -> discord.Embed:
    embed = discord.Embed(
        title=design["title"] or None,
        description=design["text"] or None,
        url=(design["link"] or None) if design["title"] else None,
        colour=discord.Colour(design["color"]),
    )
    for name, value, inline in design["fields"]:
        embed.add_field(name=name, value=value, inline=inline)
    if design["footer"]:
        embed.set_footer(text=design["footer"])
    image = imageUrl or design["image"]
    if image:
        embed.set_image(url=image)
    if not (embed.title or embed.description or embed.fields or image):
        raise DesignError("The embed is empty: add a title, some text or an image.")
    return embed


def add_link_button(view: discord.ui.View, design: dict) -> None:
    if design["button"]:
        view.add_item(discord.ui.Button(label=design["button"], url=design["link"]))


def link_view(design: dict) -> discord.ui.View | None:
    if not design["button"]:
        return None
    view = discord.ui.View(timeout=None)
    add_link_button(view, design)
    return view


def design_from_message(message: discord.Message) -> dict:
    embed = message.embeds[0]
    link, button = embed.url or "", ""
    for row in message.components:
        for item in getattr(row, "children", []):
            if getattr(item, "url", None):
                link, button = item.url, item.label or ""
                break
    return {
        "title": embed.title or "",
        "text": embed.description or "",
        "link": link,
        "button": button,
        "color": f"#{embed.colour.value:06X}" if embed.colour else "",
        "footer": embed.footer.text or "",
        "fields": [{"name": f.name, "value": f.value, "inline": bool(f.inline)} for f in embed.fields],
    }


def kept_image(embed: discord.Embed) -> str | None:
    """Discord stores an uploaded image under its own address; refer to the file again so it stays inside the embed."""
    url = embed.image.url if embed.image else None
    if not url:
        return None
    parts = urlsplit(url)
    if parts.netloc in DISCORD_FILE_HOSTS and "/attachments/" in parts.path:
        return "attachment://" + unquote(parts.path.rsplit("/", 1)[-1])
    return url


async def tell(interaction: discord.Interaction, message: str) -> None:
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


class Preview(discord.ui.View):
    def __init__(self, design: dict, image: tuple[str, bytes] | None):
        super().__init__(timeout=840)
        self.design = design
        self.image = image
        add_link_button(self, design)

    def message(self) -> dict:
        kwargs = {"embed": build_embed(self.design, f"attachment://{self.image[0]}" if self.image else None)}
        if self.image:
            kwargs["file"] = discord.File(io.BytesIO(self.image[1]), filename=self.image[0])
        return kwargs

    @discord.ui.button(label="Send", style=discord.ButtonStyle.success)
    async def send(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if self.is_finished():
            await interaction.response.defer()
            return
        self.stop()
        await interaction.response.edit_message(content="Sending...", view=None)
        kwargs = self.message()
        view = link_view(self.design)
        if view:
            kwargs["view"] = view
        try:
            await interaction.channel.send(**kwargs, allowed_mentions=discord.AllowedMentions.none())
        except discord.Forbidden:
            result = f"{NO} I need Send Messages, Embed Links and Attach Files in this channel."
        except discord.HTTPException:
            logger.exception("Could not send an /embed message in channel %s", interaction.channel_id)
            result = f"{NO} Discord refused the embed. Check the bot logs for details."
        else:
            result = "Embed sent."
        await interaction.edit_original_response(content=result, embed=None, attachments=[])

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.stop()
        await interaction.response.edit_message(content="Cancelled.", embed=None, view=None, attachments=[])


class CardButtons(discord.ui.ActionRow["CardPreview"]):
    @discord.ui.button(label="Send", style=discord.ButtonStyle.success)
    async def send(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.view.finish(interaction)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.view.stop()
        await interaction.response.edit_message(view=note_layout("Cancelled."), attachments=[])


class CardPreview(discord.ui.LayoutView):
    def __init__(self, card: dict, target: discord.Message | None = None):
        super().__init__(timeout=840)
        self.card, self.target = card, target
        self.add_item(build_container(card))
        self.add_item(discord.ui.TextDisplay(
            content="-# Only you can see this preview." + (" Send replaces the old message." if target else "")))
        self.add_item(CardButtons())

    async def finish(self, interaction: discord.Interaction) -> None:
        if self.is_finished():
            await interaction.response.defer()
            return
        self.stop()
        await interaction.response.edit_message(view=note_layout("Sending..."), attachments=[])
        nobody = discord.AllowedMentions.none()
        try:
            if self.target:
                await self.target.edit(content=None, embeds=[], attachments=card_files(self.card),
                                       view=card_layout(self.card), allowed_mentions=nobody)
            else:
                await interaction.channel.send(view=card_layout(self.card), files=card_files(self.card),
                                               allowed_mentions=nobody)
        except discord.Forbidden:
            result = f"{NO} I need Send Messages and Attach Files in this channel."
        except discord.HTTPException:
            logger.exception("Could not send an /embed card in channel %s", interaction.channel_id)
            result = f"{NO} Discord refused the embed. Check the bot logs for details."
        else:
            result = "Embed replaced." if self.target else "Embed sent."
        await interaction.edit_original_response(view=note_layout(result), attachments=[])


class EmbedForm(discord.ui.Modal):
    def __init__(self, cog: "EmbedsCog", current: dict | None = None,
                 image: tuple[str, bytes] | None = None, target: discord.Message | None = None):
        super().__init__(title="Edit embed" if target else "New embed")
        self.cog, self.current, self.image, self.target = cog, current or {}, image, target
        self.inputs = {}
        for key, label, limit, long, hint in (
            ("title", "Title", 256, False, None),
            ("text", "Text", 4000, True, "**bold**, new lines and links work here"),
            ("link", "Link", 512, False, "https://coldd.dev"),
            ("button", "Button text (needs a link)", 80, False, "Visit coldd.dev"),
            ("color", "Colour", 7, False, "Empty = coldd red"),
        ):
            box = discord.ui.TextInput(
                label=label, required=False, max_length=limit, placeholder=hint,
                default=self.current.get(key) or None,
                style=discord.TextStyle.paragraph if long else discord.TextStyle.short,
            )
            self.inputs[key] = box
            self.add_item(box)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        data = {**self.current, **{key: box.value for key, box in self.inputs.items()}}
        try:
            design = parse_design(data, self.cog.defaultColor)
            if not self.target:
                await self.cog.preview(interaction, design, self.image)
                return
            embed = build_embed(design, kept_image(self.target.embeds[0]))
        except DesignError as error:
            await tell(interaction, f"{NO} {error}")
            return
        await interaction.response.defer(ephemeral=True)
        try:
            await self.target.edit(
                embed=embed, view=link_view(design), allowed_mentions=discord.AllowedMentions.none()
            )
        except discord.HTTPException:
            logger.exception("Could not edit embed message %s", self.target.id)
            await tell(interaction, f"{NO} I couldn't edit that message.")
            return
        await tell(interaction, "Embed updated.")


class EmbedsCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.authorizedUserIds = load_authorized_user_ids()
        self.defaultColor = loadEmbedColor()
        self.editMenu = appCommands.ContextMenu(name="Edit embed", callback=self.edit_embed)
        self.editMenu.guild_only = True
        self.editMenu.default_permissions = discord.Permissions(manage_messages=True)

    async def cog_load(self) -> None:
        self.bot.tree.add_command(self.editMenu)

    async def cog_unload(self) -> None:
        self.bot.tree.remove_command(self.editMenu.name, type=self.editMenu.type)

    async def allowed(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id in self.authorizedUserIds:
            return True
        await tell(interaction, f"{NO} You are not authorized to use this command.")
        return False

    async def preview(self, interaction: discord.Interaction, design: dict,
                      image: tuple[str, bytes] | None) -> None:
        view = Preview(design, image)
        kwargs = view.message()
        text = "Only you can see this preview."
        if interaction.response.is_done():
            await interaction.followup.send(text, view=view, ephemeral=True, **kwargs)
        else:
            await interaction.response.send_message(text, view=view, ephemeral=True, **kwargs)

    @appCommands.command(name="embed", description="Make an embed, preview it, then send it in this channel")
    @appCommands.guild_only()
    @appCommands.default_permissions(manage_messages=True)
    @appCommands.describe(
        image="Banner shown at the bottom of the embed",
        design="A ready-made embed file (.zip or .json); leave empty to type it in a form",
        replace="Link of a message I sent, to swap it for this design",
    )
    async def embed(self, interaction: discord.Interaction,
                    image: discord.Attachment | None = None,
                    design: discord.Attachment | None = None,
                    replace: str | None = None) -> None:
        if not await self.allowed(interaction):
            return
        try:
            if image and (image.content_type or "").split(";")[0] not in IMAGE_TYPES:
                raise DesignError("The image must be a PNG, JPG, GIF or WebP.")
            if image and image.size > MAX_IMAGE_BYTES:
                raise DesignError("The image must be 10 MB or smaller.")
            isZip = bool(design) and design.filename.lower().endswith(".zip")
            if design and design.size > (MAX_IMAGE_BYTES if isZip else MAX_DESIGN_BYTES):
                raise DesignError("That design file is too big.")
            if replace and not design:
                raise DesignError("Attach the new design to replace a message.")
            if not design:
                # A form has to open within 3 seconds, so the image is read after it is filled in.
                form = EmbedForm(self)
                if image:
                    submit = form.on_submit

                    async def with_image(submitted: discord.Interaction) -> None:
                        await submitted.response.defer(ephemeral=True)
                        try:
                            form.image = await self.read_image(image)
                        except discord.HTTPException:
                            await tell(submitted, f"{NO} I couldn't read that image. Try again.")
                            return
                        await submit(submitted)

                    form.on_submit = with_image
                await interaction.response.send_modal(form)
                return
            await interaction.response.defer(ephemeral=True)
            raw, images = await design.read(), {}
            if isZip:
                raw, images = read_zip(raw)
            try:
                data = json.loads(raw.decode("utf-8-sig"))
            except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
                raise DesignError("I couldn't read that design file.") from None
            if isinstance(data, dict) and "blocks" in data:
                if image:
                    raise DesignError("This design brings its own images, so leave image empty.")
                card = parse_card(data, images, self.defaultColor)
                target = await self.own_message(interaction, replace) if replace else None
                await interaction.followup.send(
                    view=CardPreview(card, target), files=card_files(card), ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
                return
            if replace:
                raise DesignError("Only card designs can replace a message. Use Apps > Edit embed for this one.")
            parsed = parse_design(data, self.defaultColor)
            await self.preview(interaction, parsed, await self.read_image(image) if image else None)
        except DesignError as error:
            await tell(interaction, f"{NO} {error}")
        except discord.HTTPException:
            logger.exception("Could not prepare an /embed preview")
            await tell(interaction, f"{NO} Something went wrong. Check the bot logs for details.")

    async def own_message(self, interaction: discord.Interaction, link: str) -> discord.Message:
        match = MESSAGE_LINK.fullmatch(link.strip())
        if not match or int(match[1]) != interaction.guild_id:
            raise DesignError("Replace needs the link of a message in this server.")
        channel = interaction.guild.get_channel_or_thread(int(match[2]))
        if not isinstance(channel, discord.abc.Messageable):
            raise DesignError("I can't see that channel.")
        try:
            message = await channel.fetch_message(int(match[3]))
        except (discord.NotFound, discord.Forbidden):
            raise DesignError("I can't find that message.") from None
        if message.author.id != self.bot.user.id:
            raise DesignError("I can only replace messages that I sent.")
        return message

    async def read_image(self, image: discord.Attachment) -> tuple[str, bytes]:
        extension = IMAGE_TYPES[image.content_type.split(";")[0]]
        return f"banner.{extension}", await image.read()

    async def edit_embed(self, interaction: discord.Interaction, message: discord.Message) -> None:
        if not await self.allowed(interaction):
            return
        if message.author.id == self.bot.user.id and message.flags.components_v2:
            await tell(interaction, f"{NO} Change this one with /embed: attach the new design and paste this message's link in replace.")
            return
        if message.author.id != self.bot.user.id or not message.embeds:
            await tell(interaction, f"{NO} I can only edit embeds that I sent.")
            return
        await interaction.response.send_modal(
            EmbedForm(self, current=design_from_message(message), target=message)
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(EmbedsCog(bot))
