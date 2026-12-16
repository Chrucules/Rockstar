import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from utils.admin_controls import restricted_activity
from utils.game_admin import parse_game_id
from utils.database import EconomyError

class ControlRulesTests(unittest.TestCase):
    def test_frozen_outgoing_and_income(self):
        for kind,wallet,bank in (("pay",-1,0),("withdraw",1,-1),("gift:send",0,0),("shop:sell",1,0),
                                 ("trade:receive",0,0),("stock:sell",1,0),("business:sell",1,0),("crime",100,0)):
            self.assertEqual(restricted_activity(kind,wallet,bank),(True,True))
        for kind in ("daily","weekly","work","beg","quest"):
            self.assertEqual(restricted_activity(kind,100,0),(False,True))
        for kind in ("blackjack:result","mines:refund","poker:refund","jackpot:refund","rps:refund","receive","payout:claim"):
            self.assertEqual(restricted_activity(kind,100,0),(False,False))
        self.assertEqual(restricted_activity("owner:resetbalances",-100,-20),(False,False))

    def test_game_id_bounds(self):
        self.assertEqual(parse_game_id("123"),123)
        for bad in ("","0","-1","abc","１２３","9223372036854775808"):
            with self.assertRaises(EconomyError):
                parse_game_id(bad)

class OwnerAccessTests(unittest.IsolatedAsyncioTestCase):
    async def test_non_owner_denied_before_database_access(self):
        import config
        from cogs.economy_admin import EconomyAdmin
        i=SimpleNamespace(user=SimpleNamespace(id=int(config.OWNER_ID)+1),response=SimpleNamespace(send_message=AsyncMock()))
        action=AsyncMock()
        await EconomyAdmin(None).run(i,action)
        action.assert_not_awaited()
        i.response.send_message.assert_awaited_once_with("Owner only.",ephemeral=True)

TEST_URL=os.getenv("ROCKSTAR_TEST_DATABASE_URL")

@unittest.skipUnless(TEST_URL,"Disposable PostgreSQL test URL not configured")
class ControlsIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import asyncpg
        from utils.database import Database, SCHEMA
        self.schema="rockstar_test_"+uuid4().hex
        self.admin=await asyncpg.connect(TEST_URL)
        await self.admin.execute(f'CREATE SCHEMA "{self.schema}"')
        self.addAsyncCleanup(self.drop)
        self.db=Database()
        self.db.pool=await asyncpg.create_pool(TEST_URL,min_size=1,max_size=3,server_settings={"search_path":self.schema})
        self.addAsyncCleanup(self.db.close)
        async with self.db.pool.acquire() as c:
            await c.execute(SCHEMA)

    async def drop(self):
        await self.admin.execute(f'DROP SCHEMA "{self.schema}" CASCADE')
        await self.admin.close()

    async def test_freeze_and_maintenance_preserve_refunds(self):
        async with self.db.pool.acquire() as c,c.transaction():
            await self.db.account(c,1,10)
            await c.execute("INSERT INTO rc_account_controls VALUES(1,10,TRUE)")
        for kind,wallet in (("pay",-20),("gift:send",0),("shop:sell",50),("trade:receive",50)):
            with self.assertRaises(EconomyError):
                async with self.db.pool.acquire() as c,c.transaction():
                    await self.db.change(c,1,10,"denied:"+kind,kind,wallet)
        async with self.db.pool.acquire() as c,c.transaction():
            await c.execute("INSERT INTO rc_economy_controls VALUES(1,TRUE)")
            await self.db.payout(c,1,10,"refund","blackjack:refund",100)
        with self.assertRaises(EconomyError):
            await self.db.reward(1,10,"daily-maint","daily",1000,86400)
        async with self.db.pool.acquire() as c,c.transaction():
            await c.execute("UPDATE rc_economy_controls SET maintenance=FALSE WHERE guild_id=1")
        await self.db.reward(1,10,"daily-resumed","daily",1000,86400)
        async with self.db.pool.acquire() as c:
            self.assertEqual(await c.fetchval("SELECT wallet FROM rc_accounts WHERE guild_id=1 AND user_id=10"),2100)
            self.assertEqual(await c.fetchval("SELECT count(*) FROM rc_ledger WHERE operation_id LIKE 'denied:%'"),0)

    async def test_cancel_mines_once_even_while_frozen(self):
        from utils.game_admin import cancel_game
        async with self.db.pool.acquire() as c,c.transaction():
            await self.db.change(c,1,10,"123:stake","mines:stake",-100)
            await c.execute("CREATE TABLE rc_mines(guild_id BIGINT,user_id BIGINT,game_id TEXT,wager BIGINT)")
            await c.execute("INSERT INTO rc_mines VALUES(1,10,'123',100)")
            await c.execute("INSERT INTO rc_account_controls VALUES(1,10,TRUE)")
            await c.execute("INSERT INTO rc_economy_controls VALUES(1,TRUE)")
        async with self.db.pool.acquire() as c,c.transaction():
            with self.assertRaises(EconomyError):
                await cancel_game(self.db,c,2,"mines","123")
        async with self.db.pool.acquire() as c,c.transaction():
            self.assertEqual(await cancel_game(self.db,c,1,"mines","123"),(100,1))
        with self.assertRaises(EconomyError):
            async with self.db.pool.acquire() as c,c.transaction():
                await cancel_game(self.db,c,1,"mines","123")
        async with self.db.pool.acquire() as c:
            self.assertEqual(await c.fetchval("SELECT wallet FROM rc_accounts WHERE guild_id=1 AND user_id=10"),1000)

    async def test_reward_overflow_reserved(self):
        async with self.db.pool.acquire() as c,c.transaction():
            await self.db.change(c,1,10,"fill","owner:add",999999000)
        await self.db.reward(1,10,"daily-full","daily",1000,86400)
        async with self.db.pool.acquire() as c:
            self.assertEqual(await c.fetchval("SELECT wallet FROM rc_accounts WHERE guild_id=1 AND user_id=10"),1000000000)
            self.assertEqual(await c.fetchval("SELECT amount FROM rc_pending_payouts WHERE operation_id='daily-full'"),1000)
