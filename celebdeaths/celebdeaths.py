from datetime import datetime, timezone
import logging
import re
from urllib.parse import quote

import aiohttp
import discord
from discord.ext import tasks
from redbot.core import Config, checks, commands

log = logging.getLogger("red.celebdeaths")

WIKI_API = "https://en.wikipedia.org/w/api.php"
USER_AGENT = "RedDiscordBot-CelebDeaths/1.0 (https://github.com/anoblongbox/celebdeaths-cog)"


class CelebDeaths(commands.Cog):
    """Posts alerts when notable people are added to Wikipedia's Deaths page."""

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=9843120491)

        default_guild = {
            "channel_id": None,
            "custom_message": None,
        }
        default_global = {"seen_entries": []}

        self.config.register_guild(**default_guild)
        self.config.register_global(**default_global)

        self.session = aiohttp.ClientSession(headers={"User-Agent": USER_AGENT})
        self.check_deaths.start()

    def cog_unload(self):
        self.check_deaths.cancel()
        if self.session and not self.session.closed:
            self.bot.loop.create_task(self.session.close())

    def _clean_wikitext_line(self, line: str):
        text = line.lstrip("*").strip()
        if not text or not text.startswith("[["):
            return None

        match = re.match(r"^\[\[([^|\]]+)(?:\|([^\]]+))?\]\]", text)
        if not match:
            return None

        page_title = match.group(1).strip()
        display_name = (match.group(2) or page_title).strip()
        wiki_url = f"https://en.wikipedia.org/wiki/{quote(page_title.replace(' ', '_'))}"

        cleaned = re.sub(r"<ref[^>]*>.*?</ref>", "", text, flags=re.DOTALL)
        cleaned = re.sub(r"<ref[^/>]*/>", "", cleaned)
        cleaned = re.sub(r"\{\{[^{}]*\}\}", "", cleaned)
        cleaned = re.sub(r"\[\[(?:[^|\]]*\|)?([^\]]+)\]\]", r"\1", cleaned)
        cleaned = cleaned.replace("'''", "").replace("''", "")
        cleaned = re.sub(r"\s+", " ", cleaned).strip()

        return {
            "key": page_title,
            "name": display_name,
            "summary": cleaned,
            "url": wiki_url,
        }

    def _format_custom_message(self, template: str, entry: dict) -> str:
        if not template:
            return ""
        try:
            return template.format(
                name=entry["name"],
                summary=entry["summary"],
                date=entry["date"],
                url=entry["url"],
            )
        except Exception:
            return template

    async def fetch_deaths(self):
        now = datetime.now(timezone.utc)
        year_page = f"Deaths in {now.year}"
        month_name = now.strftime("%B")

        params = {
            "action": "parse",
            "page": year_page,
            "prop": "wikitext",
            "redirects": "true",
            "format": "json",
            "formatversion": "2",
        }

        try:
            async with self.session.get(WIKI_API, params=params, timeout=15) as resp:
                if resp.status != 200:
                    body = await resp.text()
                    log.warning("Wikipedia API returned %s: %s", resp.status, body[:300])
                    return []
                data = await resp.json()
        except Exception as e:
            log.exception("Failed to fetch Wikipedia API: %s", e)
            return []

        wikitext = data.get("parse", {}).get("wikitext", "")
        if not wikitext:
            log.warning("No wikitext found in response for page '%s'", year_page)
            return []

        month_pattern = rf"^==\s*{re.escape(month_name)}\s*==\s*$(.*?)(?=^==\s*[^=]+?\s*==\s*$|\Z)"
        month_match = re.search(month_pattern, wikitext, flags=re.MULTILINE | re.DOTALL)
        if not month_match:
            log.warning("Could not find section '%s' in '%s'", month_name, year_page)
            return []

        month_wikitext = month_match.group(1)

        entries = []
        current_day = None
        current_day_num = 0

        for raw_line in month_wikitext.splitlines():
            line = raw_line.strip()
            day_match = re.match(r"^===\s*(?:[A-Za-z]+\s+)?(\d{1,2})\s*===$", line)
            if day_match:
                current_day_num = int(day_match.group(1))
                current_day = f"{month_name} {current_day_num}, {now.year}"
                continue

            if current_day and re.match(r"^\*\s*\[\[", line):
                parsed = self._clean_wikitext_line(line)
                if parsed:
                    parsed["date"] = current_day
                    parsed["day_num"] = current_day_num
                    entries.append(parsed)

        entries.sort(key=lambda e: e["day_num"], reverse=True)

        if not entries:
            log.warning("Fetched '%s' (%s) but parsed 0 entries.", year_page, month_name)

        await self.fetch_page_images(entries)
        return entries

    @tasks.loop(minutes=15)
    async def check_deaths(self):
        entries = await self.fetch_deaths()
        if not entries:
            return

        seen = await self.config.seen_entries()
        first_run = len(seen) == 0
        new_entries = []

        for entry in entries:
            key = entry["key"]
            if key in seen:
                continue
            seen.append(key)
            if not first_run:
                new_entries.append(entry)

        await self.config.seen_entries.set(seen[-1500:])

        if first_run or not new_entries:
            return

        all_guilds = await self.config.all_guilds()
        for guild_id, data in all_guilds.items():
            channel_id = data.get("channel_id")
            if not channel_id:
                continue

            guild = self.bot.get_guild(guild_id)
            if not guild:
                continue

            channel = guild.get_channel(channel_id)
            if not channel:
                continue

            custom_template = data.get("custom_message")

            for entry in new_entries:
                content = self._format_custom_message(custom_template, entry) or None
                embed = discord.Embed(
                    title=entry["name"],
                    url=entry["url"],
                    description=entry["summary"],
                    color=discord.Color.dark_grey(),
                )
                embed.set_footer(text=f"Wikipedia • {entry['date']}")
                if entry.get("image"):
                    embed.set_thumbnail(url=entry["image"])
                try:
                    await channel.send(content=content, embed=embed)
                except discord.Forbidden:
                    continue

    @check_deaths.before_loop
    async def before_check_deaths(self):
        await self.bot.wait_until_ready()

    @commands.group()
    @checks.admin_or_permissions(manage_guild=True)
    async def deathset(self, ctx):
        """Settings for Wikipedia Death alerts."""
        pass

    @deathset.command(name="channel")
    async def set_channel(self, ctx, channel: discord.TextChannel = None):
        """Set the channel for alerts. Leave blank to disable."""
        if channel is None:
            await self.config.guild(ctx.guild).channel_id.set(None)
            await ctx.send("Death alerts have been disabled.")
        else:
            await self.config.guild(ctx.guild).channel_id.set(channel.id)
            await ctx.send(f"Death alerts will now be posted in {channel.mention}.")

    @deathset.command(name="message")
    async def set_message(self, ctx, *, message: str = None):
        """Set custom message. Placeholders: {name}, {summary}, {date}, {url}."""
        if message is None:
            await self.config.guild(ctx.guild).custom_message.set(None)
            await ctx.send("Custom death alert message cleared.")
        else:
            await self.config.guild(ctx.guild).custom_message.set(message)
            await ctx.send(f"Custom message saved. Example preview:\n> {message}")

    @deathset.command(name="latest")
    async def force_latest(self, ctx):
        """Show the most recent entry currently on Wikipedia's Deaths page."""
        entries = await self.fetch_deaths()
        if not entries:
            await ctx.send("Could not fetch Wikipedia's Deaths page right now.")
            return
        entry = entries[0]
        custom_template = await self.config.guild(ctx.guild).custom_message()
        content = self._format_custom_message(custom_template, entry) or None
        embed = discord.Embed(
            title=entry["name"],
            url=entry["url"],
            description=entry["summary"],
            color=discord.Color.dark_grey(),
        )
        embed.set_footer(text=f"Wikipedia • {entry['date']}")

        if entry.get("image"):
            embed.set_thumbnail(url=entry["image"])

        await ctx.send(content=content, embed=embed)

    async def fetch_page_images(self, entries):
        """Fetch Wikipedia thumbnails for death entries."""
        if not entries:
            return

        for i in range(0, len(entries), 50):
            batch = entries[i:i + 50]

            params = {
                "action": "query",
                "prop": "pageimages",
                "titles": "|".join(entry["key"] for entry in batch),
                "piprop": "thumbnail",
                "pithumbsize": 400,
                "redirects": 1,
                "format": "json",
                "formatversion": "2",
            }

            try:
                async with self.session.get(
                    WIKI_API, params=params, timeout=15
                ) as resp:
                    if resp.status != 200:
                        log.warning(
                            "Wikipedia PageImages API returned %s",
                            resp.status,
                        )
                        continue

                    data = await resp.json()

                pages = data.get("query", {}).get("pages", [])

                # Map returned article titles to their thumbnails.
                images = {
                    page["title"].casefold(): page.get(
                        "thumbnail", {}
                    ).get("source")
                    for page in pages
                    if page.get("thumbnail", {}).get("source")
                }

                for entry in batch:
                    entry["image"] = images.get(entry["key"].casefold())

            except Exception:
                log.exception("Failed to fetch Wikipedia page images")

        # Entries without an image remain valid announcements.
        for entry in entries:
            entry.setdefault("image", None)