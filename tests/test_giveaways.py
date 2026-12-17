"""Free giveaway state, component routing and delivery regression tests."""
import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import discord
from cogs.giveaways import Giveaways, GiveawayView, giveaway_embed
from utils.giveaways import GiveawayStore, GiveawayError, duration_seconds, message_id
from config import EMBED_COLOR, FOOTER_TEXT


class GiveawayUnitTests(unittest.IsolatedAsyncioTestCase):
    async def test_duration_and_id_validation(self):
        self.assertEqual(duration_seconds("2h"),7200)
        self.assertEqual(duration_seconds("30d"),2592000)
        for bad in ("0m","31d","-1h","1s","soon","9999999999h"):
            with self.assertRaises(GiveawayError):
                duration_seconds(bad)
        for bad in ("0","abc","9223372036854775808","1 OR 1=1"):
            with self.assertRaises(GiveawayError):
                message_id(bad)
        self.assertEqual(message_id("123"),123)

    async def test_component_ids_are_persistent_and_callbacks_route(self):
        cog=SimpleNamespace(entry=AsyncMock())
        view=GiveawayView(cog)
        self.addCleanup(view.stop)
        self.assertTrue(view.is_persistent())
        self.assertEqual({child.custom_id for child in view.children},
            {"rockstar:giveaway:enter:v1","rockstar:giveaway:leave:v1"})
        i=object()
        await view.children[0].callback(i)
        cog.entry.assert_awaited_once_with(i,True)
        cog.entry.reset_mock()
        await view.children[1].callback(i)
        cog.entry.assert_awaited_once_with(i,False)

    async def test_every_management_command_has_runtime_permission_check(self):
        cog=Giveaways(None)
        self.assertEqual({cmd.name for cmd in cog.giveaway.commands},{"start","end","cancel","reroll"})
        self.assertTrue(cog.giveaway.default_permissions.manage_messages)
        for cmd in cog.giveaway.commands:
            self.assertTrue(cmd.checks,cmd.name)
            denied=SimpleNamespace(permissions=discord.Permissions.none())
            with self.assertRaises(discord.app_commands.MissingPermissions):
                await discord.utils.maybe_coroutine(cmd.checks[0],denied)
            allowed=SimpleNamespace(permissions=discord.Permissions(manage_messages=True))
            self.assertTrue(await discord.utils.maybe_coroutine(cmd.checks[0],allowed))

    async def test_embed_signature_and_result(self):
        from datetime import datetime,timezone
        row=dict(prize="Nitro",host_id=7,entries=2,winner_count=1,ends_at=datetime.now(timezone.utc),
                 status="ended",draw_number=1,winners=[9],message_id=123)
        embed=giveaway_embed(row)
        self.assertEqual(embed.color.value,EMBED_COLOR)
        self.assertEqual(embed.footer.text,f"⭐ Rockstar Giveaways\n{FOOTER_TEXT}")
        self.assertIn("<@9>",embed.fields[-2].value)


@unittest.skipUnless(os.environ.get("ROCKSTAR_TEST_DATABASE_URL"),"Disposable PostgreSQL test URL not configured")
class GiveawayIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import asyncpg
        self.url=os.environ["ROCKSTAR_TEST_DATABASE_URL"]
        self.schema="giveaway_test_"+uuid4().hex
        self.conn=await asyncpg.connect(self.url)
        await self.conn.execute(f'CREATE SCHEMA "{self.schema}"')
        self.pool=await asyncpg.create_pool(self.url,min_size=1,max_size=5,server_settings={"search_path":self.schema})
        self.addAsyncCleanup(self.cleanup)
        self.store=GiveawayStore(self.pool)
        await self.store.initialize()

    async def cleanup(self):
        await self.pool.close()
        await self.conn.execute(f'DROP SCHEMA "{self.schema}" CASCADE')
        await self.conn.close()

    async def create(self,mid=100,winners=2):
        await self.store.create(mid,1,2,10,"Nitro",winners,3600)

    async def test_concurrent_entry_leave_and_guild_scope(self):
        await self.create()
        outcomes=await asyncio.gather(*(self.store.entry(100,1,2,20,True) for _ in range(5)))
        self.assertEqual(outcomes.count("You're entered! 🎉"),1)
        self.assertEqual((await self.store.snapshot(100))["entries"],1)
        for g,c,u in ((2,2,30),(1,3,30),(1,2,10)):
            with self.assertRaises(GiveawayError):
                await self.store.entry(100,g,c,u,True)
        await self.store.entry(100,1,2,20,False)
        self.assertEqual((await self.store.snapshot(100))["entries"],0)
        await self.store.entry(100,1,2,20,False)
        self.assertEqual((await self.store.snapshot(100))["revision"],2)

    async def test_restart_catchup_draw_once_and_reroll_distinct(self):
        await self.create()
        for p in (20,30,40,50,60):
            await self.store.entry(100,1,2,p,True)
        async with self.pool.acquire() as c:
            await c.execute("UPDATE rockstar_giveaways SET ends_at=now()-interval '1 second'")
        restarted=GiveawayStore(self.pool)
        await restarted.initialize()
        self.assertEqual([r["message_id"] for r in await restarted.due()],[100])
        with self.assertRaises(GiveawayError):
            await restarted.entry(100,1,2,70,True)
        results=await asyncio.gather(*(restarted.finish(100,1,"expire") for _ in range(5)))
        self.assertEqual(results.count(True),1)
        row=await restarted.snapshot(100)
        self.assertEqual(row["status"],"ended")
        self.assertEqual(len(row["winners"]),2)
        first=set(row["winners"])
        await restarted.mark_announced(100,1)
        await restarted.finish(100,1,"reroll")
        second=await restarted.snapshot(100)
        self.assertEqual(len(second["winners"]),2)
        self.assertTrue(first.isdisjoint(second["winners"]))
        await restarted.mark_announced(100,2)
        await restarted.finish(100,1,"reroll")
        third=await restarted.snapshot(100)
        self.assertEqual(len(third["winners"]),1)
        self.assertEqual(len(set(third["all_winners"])),5)
        await restarted.mark_announced(100,3)
        with self.assertRaises(GiveawayError):
            await restarted.finish(100,1,"reroll")

    async def test_early_end_cancel_empty_and_insufficient_entries(self):
        await self.create(100,3)
        await self.store.entry(100,1,2,20,True)
        await self.store.finish(100,1,"end")
        self.assertEqual((await self.store.snapshot(100))["winners"],[20])
        with self.assertRaises(GiveawayError):
            await self.store.finish(100,1,"end")
        await self.create(101)
        await self.store.finish(101,1,"cancel")
        self.assertEqual((await self.store.snapshot(101))["status"],"canceled")
        self.assertEqual((await self.store.snapshot(101))["winners"],[])
        with self.assertRaises(GiveawayError):
            await self.store.entry(101,1,2,20,True)
        await self.create(102)
        await self.store.finish(102,1,"end")
        self.assertEqual((await self.store.snapshot(102))["winners"],[])

    async def test_buttons_update_count_and_close_announcement_once(self):
        await self.create()
        message=SimpleNamespace(id=100,edit=AsyncMock())
        channel=SimpleNamespace(get_partial_message=Mock(return_value=message),send=AsyncMock())
        bot=SimpleNamespace(get_channel=Mock(return_value=channel))
        cog=Giveaways(bot)
        cog.store=self.store
        def interaction(uid):
            return SimpleNamespace(guild_id=1,channel_id=2,message=message,user=SimpleNamespace(id=uid,bot=False),
                response=SimpleNamespace(defer=AsyncMock(),send_message=AsyncMock()),followup=SimpleNamespace(send=AsyncMock()))
        await cog.deliver(100)
        first_view=message.edit.call_args.kwargs["view"]
        await first_view.children[0].callback(interaction(20))
        current=message.edit.call_args.kwargs["embed"]
        self.assertEqual(next(f.value for f in current.fields if f.name=="Entries"),"1")
        # Recreate cog and view to simulate restart with a stored message.
        restarted=Giveaways(bot)
        restarted.store=GiveawayStore(self.pool)
        view=GiveawayView(restarted)
        await view.children[0].callback(interaction(30))
        await view.children[1].callback(interaction(30))
        await restarted.store.finish(100,1,"end")
        await asyncio.gather(restarted.deliver(100),cog.deliver(100))
        self.assertIsNone(message.edit.call_args.kwargs["view"])
        self.assertIn("<@20>",channel.send.call_args.args[0])
        await restarted.deliver(100)
        channel.send.assert_awaited_once()
        self.assertEqual(await restarted.store.dirty(),[])
        self.assertEqual((await restarted.store.snapshot(100))["announced_draw"],1)
