"""Offline registration checks using pinned Discord.py, without connecting."""
import importlib
import inspect
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

import discord
from discord.ext import commands
from cogs.help import catalog, HelpView
from cogs.moderation import Moderation

class StartupTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_cogs_import_and_commands_register(self):
        bot=commands.Bot(command_prefix="!",intents=discord.Intents.none())
        self.addAsyncCleanup(bot.close)
        cogs={}
        for path in Path("cogs").glob("*.py"):
            if path.name=="__init__.py":
                continue
            module=importlib.import_module("cogs."+path.stem)
            for _,cls in inspect.getmembers(module,inspect.isclass):
                if cls.__module__!=module.__name__ or not issubclass(cls,commands.Cog):
                    continue
                cog=cls(bot)
                cogs[cog.qualified_name]=cog
                for cmd in cog.get_app_commands():
                    bot.tree.add_command(cmd)
        names={c.name for c in bot.tree.get_commands()}
        self.assertLessEqual(len(names),100)
        self.assertTrue({"help","balance","economyadmin","blackjack","autorole","cosmetic","trade","wordle"}<=names)
        self.assertTrue({"play","skip","queue","pause","resume","stop","volume"}.isdisjoint(names))
        fake=SimpleNamespace(cogs=cogs,get_cog=cogs.get)
        public=catalog(fake,False)
        owner=catalog(fake,True)
        self.assertNotIn("Owner",public)
        self.assertIn("Owner",owner)
        self.assertTrue(any(name=="economyadmin freeze" for name,_ in owner["Owner"][1]))
        view=HelpView(1,owner)
        self.addCleanup(view.stop)
        self.assertTrue(view.render().description)
        print(f"Offline registration: {len(names)} top-level commands/groups, {len(cogs)} cogs")

    async def test_snipe_cache_is_channel_scoped_and_bounded(self):
        cog=Moderation(None)
        cog.remember(cog.deleted_messages,(1,99),("author","old"))
        self.assertIsNone(cog.recall(cog.deleted_messages,(2,99)))
        self.assertEqual(cog.recall(cog.deleted_messages,(1,99)),("author","old"))
        cog.deleted_messages[(1,99)]=(time.monotonic()-901,("author","old"))
        self.assertIsNone(cog.recall(cog.deleted_messages,(1,99)))
        for i in range(1005):
            cog.remember(cog.deleted_messages,(1,i),("author","message"))
        self.assertEqual(len(cog.deleted_messages),1000)

    async def test_global_bot_switch_and_owner_bypass(self):
        from unittest.mock import AsyncMock, patch
        from bot import Rockstar
        import config
        bot = Rockstar()
        self.addAsyncCleanup(bot.close)
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=config.OWNER_ID + 1),
            response=SimpleNamespace(send_message=AsyncMock()),
        )
        with patch.object(config, "BOT_ENABLED", True):
            self.assertTrue(await bot.tree.interaction_check(interaction))
        with patch.object(config, "BOT_ENABLED", False):
            self.assertFalse(await bot.tree.interaction_check(interaction))
            interaction.response.send_message.assert_awaited_once_with(
                "⭐ Rockstar is currently disabled.", ephemeral=True
            )
            interaction.user.id = config.OWNER_ID
            self.assertTrue(await bot.tree.interaction_check(interaction))

    async def test_error_handler_records_on_correct_bot_and_uses_followup(self):
        from unittest.mock import AsyncMock, Mock
        from bot import Rockstar
        bot = Rockstar()
        self.addAsyncCleanup(bot.close)
        interaction = SimpleNamespace(
            command=SimpleNamespace(qualified_name="test"),
            guild_id=1,
            response=SimpleNamespace(is_done=Mock(return_value=True), send_message=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        await bot.tree.on_error(interaction, discord.app_commands.CheckFailure("private details"))
        self.assertEqual(bot.recent_command_errors[-1][2:], ("test", "CheckFailure"))
        interaction.followup.send.assert_awaited_once_with(
            "You do not have permission to use this command.", ephemeral=True
        )
        interaction.response.send_message.assert_not_awaited()
