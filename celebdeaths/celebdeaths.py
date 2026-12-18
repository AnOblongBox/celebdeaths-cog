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
USER_AGENT = "RedDiscordBot-CelebDeaths/1.0 (https://github.com/Cog-Creators/Red-DiscordBot; your_email@example.com)"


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
    self.bot.loop.create_task(self.session.close())

  def _clean_wikitext_line(self, line: str):
    """Turn a raw Wikipedia bullet line into a dict with name, summary, and url."""
    text = line.lstrip("*").strip()
    if not text or not text.startswith("[["):
      return None

    match = re.match(r"^\[\[([^\vert{}\]]+)(?:\Vert{}([^\]]+))?\]\]", text)
    if not match:
      return None

    page_title = match.group(1).strip()
    display_name = (match.group(2) or page_title).strip()
    wiki_url = f"https://en.wikipedia.org/wiki/{quote(page_title.replace(' ', '_'))}"

    cleaned = re.sub(r"<ref[^>]*>.*?</ref>", "", text, flags=re.DOTALL)
    cleaned = re.sub(r"<ref[^/>]*/>", "", cleaned)
    cleaned = re.sub(r"\{\{[^{}]*\}\}", "", cleaned)
    cleaned = re.sub(r"\[\[(?:[^\vert{}\]]*\Vert{})?([^\]]+)\]\]", r"\1", cleaned)
    cleaned = cleaned.replace("'''", "").replace("''", "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()

    return {
        "key": page_title,
        "name": display_name,
        "summary": cleaned,
        "url": wiki_url,
    }

  def _format_custom_message(self, template: str, entry: dict) -> str:
    """Safely format a guild's custom message with entry placeholders."""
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
    """Dynamically fetch and parse the current month/year from Wikipedia."""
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

    month_match = re.search(
        rf"^==\s*{re.escape(month_name)}\s*==\s*$(.*?)(?=^==\s*[^=]+?\s*==\s*$|\Z)",
        wikitext,
        flags=re.MULTILINE | re.DOTALL,
    )
    if not month_match:
      log.warning("Could not find section '%s' in '%s'", month_name, year_page)
      return []

    month_wikitext = month_match.group(1)

    entries = []
    current_day = None
    current_day_num = 0

    for raw_line in month_wikitext.splitlines():
      line = raw_line.strip()
      # Handles both "===17===" and "=== December 17 ==="
      day_match = re.match(r"^===\s*(?:[A-Za-z]+\s+)?(\d{1,2})\s*===$", line)
