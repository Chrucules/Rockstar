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
