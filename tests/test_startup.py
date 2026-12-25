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
        self.assertTrue({"help","balance","economyadmin","blackjack","autorole","cosmetic","trade","wordle","giveaway","removerole"}<=names)
        self.assertTrue({"play","music","antiraid","antinuke"}.isdisjoint(names))
        self.assertNotIn("Music", cogs)
        fake=SimpleNamespace(cogs=cogs,get_cog=cogs.get)
        public=catalog(fake,False)
        owner=catalog(fake,True)
        self.assertNotIn("Owner",public)
        self.assertIn("Owner",owner)
        self.assertIn("Giveaways",public)
        self.assertIn("Protection",cogs)
        self.assertEqual(cogs["Protection"].get_app_commands(),[])
        self.assertFalse(any(name.startswith(("antiraid","antinuke")) for _,commands_ in public.values() for name,_ in commands_))
        self.assertNotIn("Music", public)
        self.assertNotIn("Music", owner)
        self.assertTrue(any(name=="economyadmin freeze" for name,_ in owner["Owner"][1]))
        view=HelpView(1,owner)
        self.addCleanup(view.stop)
        self.assertTrue(view.render().description)
        print(f"Offline registration: {len(names)} top-level commands/groups, {len(cogs)} cogs")

    async def test_terminal_help_home_category_pagination_and_access(self):
        from unittest.mock import AsyncMock,PropertyMock,patch
        from config import EMBED_COLOR,FOOTER_TEXT
        categories={"Moderation":("🛡️",[(f"command{i:02d}","Description") for i in range(12)]),
                    "Utility":("🛠️",[("help","Browse commands")])}
        view=HelpView(10,categories)
        self.addCleanup(view.stop)
        home=view.render()
        self.assertEqual(home.title,"⭐ ROCKSTAR // SYSTEM")
        self.assertEqual(home.color.value,EMBED_COLOR)
        self.assertIn("```ansi",home.description)
        self.assertIn("SECURITY",home.description)
        self.assertIn("UTILITIES",home.description)
        self.assertIn("STANDARD",home.description)
        self.assertNotIn("ADMINISTRATION",home.description)
        self.assertIn(FOOTER_TEXT,home.footer.text)
        self.assertTrue(view.previous.disabled and view.next.disabled and view.home.disabled)
        self.assertFalse(any(o.default for o in view.menu.options))
        self.assertEqual([o.label for o in view.menu.options],["Security","Utilities"])
        i=SimpleNamespace(user=SimpleNamespace(id=10),response=SimpleNamespace(edit_message=AsyncMock(),send_message=AsyncMock()))
        self.assertTrue(await view.interaction_check(i))
        with patch.object(discord.ui.Select,"values",new_callable=PropertyMock,return_value=["Moderation"]):
            await view.choose(i)
        category=i.response.edit_message.call_args.kwargs["embed"]
        self.assertEqual(category.title,"⭐ ROCKSTAR // SECURITY")
        self.assertIn("01/02",category.description)
        self.assertIn("/command00",category.description)
        self.assertNotIn("/command09",category.description)
        self.assertTrue(view.previous.disabled)
        self.assertFalse(view.home.disabled or view.next.disabled)
        self.assertTrue(view.menu.options[0].default)
        await view.next_page(i)
        second=i.response.edit_message.call_args.kwargs["embed"]
        self.assertIn("02/02",second.description)
        self.assertIn("/command09",second.description)
        self.assertTrue(view.next.disabled)
        await view.prev_page(i)
        self.assertEqual(view.page,0)
        await view.go_home(i)
        self.assertIsNone(view.category)
        self.assertTrue(view.home.disabled)
        i.user.id=11
        self.assertFalse(await view.interaction_check(i))
        i.response.send_message.assert_awaited_once()
        view.message=SimpleNamespace(edit=AsyncMock())
        await view.on_timeout()
        self.assertTrue(all(child.disabled for child in view.children))
        view.message.edit.assert_awaited_once_with(view=view)
        private=HelpView(10,{**categories,"Owner":("👑",[("eval","Owner command")])})
        self.addCleanup(private.stop)
        self.assertIn("ADMINISTRATION",private.render().description)
        self.assertIn("OWNER",private.render().description)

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

    async def test_staging_sync_uses_only_test_guild(self):
        from unittest.mock import AsyncMock, patch
        from bot import Rockstar
        import config
        bot=Rockstar()
        self.addAsyncCleanup(bot.close)
        @discord.app_commands.command(name="stagingprobe")
        async def probe(interaction:discord.Interaction):
            pass
        bot.tree.add_command(probe)
        bot.load_extension=AsyncMock()
        bot.tree.sync=AsyncMock(return_value=[probe])
        with patch.object(config,"TEST_GUILD_ID",123456):
            await bot.setup_hook()
        self.assertEqual(bot.load_extension.await_args_list[0].args,("cogs.economy",))
        bot.tree.sync.assert_awaited_once_with(guild=discord.Object(id=123456))
        self.assertEqual(bot.tree.get_commands(guild=discord.Object(id=123456)),[probe])

    async def test_failed_cog_load_aborts_global_and_staging_sync(self):
        from unittest.mock import AsyncMock, patch
        from bot import Rockstar
        import config
        for test_guild in (None,123456):
            bot=Rockstar()
            self.addAsyncCleanup(bot.close)
            bot.load_extension=AsyncMock(side_effect=RuntimeError("test failure"))
            bot.tree.sync=AsyncMock()
            with patch.object(config,"TEST_GUILD_ID",test_guild):
                with self.assertRaisesRegex(RuntimeError,"command sync aborted"):
                    await bot.setup_hook()
            bot.tree.sync.assert_not_awaited()
