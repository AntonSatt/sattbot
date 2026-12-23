"""Checks that a finished image works, without Discord.

    docker run --rm --interactive --network none IMAGE python - < tests/smoke_test.py

The container has neither a token nor a network, so nothing in here can log in.
"""

import asyncio
import json
import os
import subprocess
import sys
import traceback

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

import config
from bot import EXTENSIONS, SattBot
from cogs.rss import _build_daily_embeds
from database import Database
from utils.api import fetch_rss_feed

GUILD, CHANNEL, ROLE = 1_400_000_000_000_000_001, 1_400_000_000_000_000_002, 1_400_000_000_000_000_003

FEED = """<rss version="2.0"><channel><item>
<title>Today's brief</title><link>https://example.com/brief</link>
<description><![CDATA[<p>Main Headlines</p>
<ul>
<li>First story</li>
</ul>]]></description>
</item></channel></rss>"""


def check_image() -> None:
    # These come first: with a token or another database, this is not a throwaway container.
    assert not config.DISCORD_TOKEN, "there is a token here, refusing to run"
    assert config.DATABASE_PATH == "/app/data/sattbot.db", config.DATABASE_PATH
    assert os.getuid() != 0, "runs as root"
    # The bot itself starts, and stops because it has no token.
    started = subprocess.run([sys.executable, "bot.py"], capture_output=True, text=True, timeout=60)
    assert started.returncode == 1 and "DISCORD_TOKEN not set" in started.stderr, started.stderr


async def check_database() -> None:
    """What is saved is still there after a restart, when the migrations run again."""
    db = Database(config.DATABASE_PATH)
    await db.connect()
    await db.ensure_guild(GUILD)
    await db.update_guild_setting(GUILD, "scan_limit", 42)
    await db.set_command_access(GUILD, "ping", "restricted")
    await db.add_command_role(GUILD, "ping", ROLE)
    await db.set_modlog_channel(GUILD, CHANNEL)
    await db.set_rss_channel(GUILD, CHANNEL)
    item = {"title": "Brief", "link": "https://example.com/brief"}
    assert await db.store_rss_items(GUILD, [item, item]) == 1, "duplicates are stored"
    await db.save_qotd_poll(GUILD, CHANNEL, 1, "Question?", "{}", "2026-01-01 00:00:00")
    await db.close()

    await db.connect()
    settings = await db.get_guild_settings(GUILD)
    assert settings["scan_limit"] == 42 and settings["ai_model"] == config.DEFAULT_AI_MODEL, settings
    assert await db.get_command_access(GUILD, "ping") == "restricted"
    assert await db.get_command_roles(GUILD, "ping") == [ROLE]
    assert await db.get_modlog_channel(GUILD) == CHANNEL
    assert await db.get_rss_guilds() == [(GUILD, CHANNEL)]
    (poll,) = await db.get_pending_qotd_reveals()
    await db.mark_qotd_revealed(poll["id"])
    assert await db.get_pending_qotd_reveals() == []
    await db.remove_guild(GUILD)
    assert await db.get_guild_settings(GUILD) is None
    await db.close()


async def check_bot() -> int:
    """Every extension loads and every command can be described to Discord."""
    bot = SattBot(Database(config.DATABASE_PATH))
    commands = []

    async def build_commands() -> None:
        commands.extend(command.to_dict(bot.tree) for command in bot.tree.get_commands())

    bot.tree.sync = build_commands  # builds what would be sent, and sends nothing
    async with bot:
        await bot.setup_hook()
        # setup_hook only logs an extension that fails, so count them here.
        assert set(bot.extensions) == set(EXTENSIONS), set(EXTENSIONS) - set(bot.extensions)
        json.dumps(commands)
        missing = config.DEFAULT_COMMAND_ACCESS.keys() - {command["name"] for command in commands}
        assert not missing, missing
        await asyncio.sleep(0.1)
        rss = bot.get_cog("RSS")
        for loop in (rss.daily_post, rss.daily_qotd, rss.qotd_reveal_check, rss.cleanup_old_items):
            assert loop.is_running() and not loop.failed(), loop.coro.__name__
    return len(commands)


async def check_feed() -> None:
    """A feed is fetched over HTTP, from this container, and becomes an embed."""

    async def feed(_: web.Request) -> web.Response:
        return web.Response(text=FEED, content_type="application/rss+xml")

    app = web.Application()
    app.router.add_get("/rss", feed)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        config.METACURATE_RSS_URL = str(server.make_url("/rss"))
        items = await fetch_rss_feed(session)
    (embed,) = _build_daily_embeds(items)
    assert embed.title == "Today's brief" and "First story" in embed.fields[0].value, embed.to_dict()


async def main() -> None:
    await check_database()
    count = await check_bot()
    await check_feed()
    print(f"smoke test ok: {len(EXTENSIONS)} extensions, {count} commands, database and feed")


check_image()
try:
    asyncio.run(main())
except Exception:
    # The thread of an open database keeps Python alive, so end it here instead.
    traceback.print_exc()
    os._exit(1)
