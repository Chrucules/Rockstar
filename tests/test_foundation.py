import asyncio
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit,urlunsplit,parse_qsl,urlencode
from uuid import uuid4
from utils.database import EconomyError

TEST_URL=os.getenv("ROCKSTAR_TEST_DATABASE_URL")

@unittest.skipUnless(TEST_URL,"Disposable PostgreSQL test URL not configured")
class FoundationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import asyncpg
        from utils.database import Database, SCHEMA
        self.schema="rockstar_test_"+uuid4().hex
        self.conn=await asyncpg.connect(TEST_URL)
        await self.conn.execute(f'CREATE SCHEMA "{self.schema}"')
        self.addAsyncCleanup(self.drop)
        self.db=Database()
        self.db.pool=await asyncpg.create_pool(TEST_URL,min_size=1,max_size=8,server_settings={"search_path":self.schema})
        self.addAsyncCleanup(self.db.close)
        async with self.db.pool.acquire() as c:
            await c.execute(SCHEMA)
        self.bot=SimpleNamespace(get_cog=lambda _:SimpleNamespace(db=self.db))
        self.ids=iter(range(100,10000))

    async def drop(self):
        if self.db.pool is not None:
            await self.db.close()
        await self.conn.execute(f'DROP SCHEMA "{self.schema}" CASCADE')
        await self.conn.close()

    def interaction(self,user):
        return SimpleNamespace(id=next(self.ids),guild_id=1,user=SimpleNamespace(id=user),
            response=SimpleNamespace(defer=AsyncMock()),followup=SimpleNamespace(send=AsyncMock()))

    async def test_concurrent_account_creation_and_duplicate_transfer(self):
        opened=await asyncio.gather(*(self.db.balance(1,10) for _ in range(8)))
        self.assertTrue(all(r["wallet"]==1000 for r in opened))
        results=await asyncio.gather(*(self.db.pay(1,10,20,"duplicate",100) for _ in range(2)),return_exceptions=True)
        self.assertEqual(sum(isinstance(r,EconomyError) for r in results),1)
        self.assertEqual(await self.db.balance(1,10),{"wallet":900,"bank":0})
        self.assertEqual(await self.db.balance(1,20),{"wallet":1100,"bank":0})
        self.assertEqual(await self.db.balance(2,10),{"wallet":1000,"bank":0})
        from utils.reconciliation import account_reconciliation
        async with self.db.pool.acquire() as c:
            self.assertEqual(await c.fetchval("SELECT count(*) FROM rc_ledger WHERE guild_id=1 AND user_id=10 AND kind='account:open'"),1)
            self.assertEqual(await account_reconciliation(c,1),[])

    async def test_reciprocal_transfers_and_cooldown_race(self):
        await asyncio.gather(*(self.db.pay(1,10 if n%2 else 20,20 if n%2 else 10,f"pair:{n}",1) for n in range(20)))
        self.assertEqual((await self.db.balance(1,10))["wallet"],1000)
        self.assertEqual((await self.db.balance(1,20))["wallet"],1000)
        results=await asyncio.gather(*(self.db.reward(1,10,f"reward:{n}","daily",1000,86400) for n in range(4)),return_exceptions=True)
        self.assertEqual(sum(isinstance(r,EconomyError) for r in results),3)
        self.assertEqual((await self.db.balance(1,10))["wallet"],2000)

    async def test_transfer_overflow_and_claim_race(self):
        async with self.db.pool.acquire() as c,c.transaction():
            await self.db.change(c,1,20,"cap","owner:add",999998950)
        self.assertEqual(await self.db.pay(1,10,20,"transfer",100),50)
        self.assertEqual((await self.db.balance(1,20))["wallet"],1000000000)
        await self.db.move(1,20,"deposit",100,True)
        results=await asyncio.gather(*(self.db.claim_payouts(1,20,f"claim:{x}") for x in range(4)))
        self.assertEqual(sum(r[0] for r in results),50)
        self.assertEqual(await self.db.balance(1,20),{"wallet":999999950,"bank":100})
        async with self.db.pool.acquire() as c:
            self.assertEqual(await c.fetchval("SELECT amount FROM rc_pending_payouts WHERE operation_id='transfer:in'"),0)
            from utils.reconciliation import account_reconciliation,payout_discrepancies
            self.assertEqual(await account_reconciliation(c,1),[])
            self.assertEqual(await payout_discrepancies(c,1),0)

    async def test_legacy_opening_reconciliation_is_non_destructive(self):
        from utils.reconciliation import account_reconciliation
        async with self.db.pool.acquire() as c,c.transaction():
            await c.execute("INSERT INTO rc_accounts VALUES(1,10,900,100),(1,20,1234,0)")
            await c.execute("INSERT INTO rc_ledger(operation_id,guild_id,user_id,kind,wallet_delta,bank_delta) VALUES('legacydeposit',1,10,'deposit',-100,100)")
            await self.db.backfill_openings(c)
            await self.db.backfill_openings(c)
            self.assertEqual(await c.fetchval("SELECT count(*) FROM rc_ledger WHERE kind='account:opening_backfill'"),1)
            self.assertEqual([r["user_id"] for r in await account_reconciliation(c,1)],[20])
            self.assertEqual(await c.fetchval("SELECT wallet FROM rc_accounts WHERE user_id=20"),1234)

    async def test_concurrent_daily_wager_limit(self):
        await self.db.balance(1,10)
        async with self.db.pool.acquire() as c:
            await c.execute("INSERT INTO rc_casino_limits(guild_id,user_id,daily_limit) VALUES(1,10,100)")
        async def wager(n):
            async with self.db.pool.acquire() as c,c.transaction():
                await self.db.change(c,1,10,f"wager:{n}","dice:stake",-60)
        result=await asyncio.gather(wager(1),wager(2),return_exceptions=True)
        self.assertEqual(sum(isinstance(r,EconomyError) for r in result),1)
        self.assertEqual((await self.db.balance(1,10))["wallet"],940)

    async def test_networth_snapshot_handles_legacy_businesses(self):
        from cogs.economy_extras import EconomyExtras
        from cogs.shop import SCHEMA
        async with self.db.pool.acquire() as c,c.transaction():
            await self.db.account(c,1,10)
            await c.execute("CREATE TABLE rc_businesses(guild_id BIGINT,user_id BIGINT,kind TEXT)")
            await c.execute("INSERT INTO rc_businesses VALUES(1,10,'lemonade')")
            await c.execute(SCHEMA)
            await c.execute("INSERT INTO rc_inventory VALUES(1,10,'ring',2)")
            await c.execute("INSERT INTO rc_collectibles VALUES(1,'gold_record',1,10)")
            await c.execute("CREATE TABLE rc_shares(guild_id BIGINT,user_id BIGINT,ticker TEXT,quantity BIGINT)")
            await c.execute("INSERT INTO rc_shares VALUES(1,10,'RST',2)")
        cog=EconomyExtras(self.bot)
        a,b=await asyncio.gather(cog.valuation_snapshot(self.db,1),cog.valuation_snapshot(self.db,1))
        self.assertEqual(a,b)
        self.assertEqual(a[10]["Businesses"],2500)
        self.assertEqual(a[10]["Inventory"],55000)
        self.assertGreater(a[10]["Shares"],0)
        async with self.db.pool.acquire() as c:
            self.assertFalse(await c.fetchval("""SELECT 1 FROM information_schema.columns
                WHERE table_schema=$1 AND table_name='rc_businesses' AND column_name='level'""",self.schema))

    async def test_expired_blackjack_hit_auto_stands(self):
        from cogs.blackjack import Blackjack
        cog=Blackjack(self.bot)
        async with self.db.pool.acquire() as c,c.transaction():
            await cog.schema(c)
            await self.db.change(c,1,10,"123:stake","blackjack:stake",-100)
            await c.execute("""INSERT INTO rc_blackjack(guild_id,user_id,game_id,wager,state,expires)
                VALUES(1,10,'123',100,$1,now()-interval '1 second')""",json.dumps({"player":[10,6],"dealer":[10,7],"deck":[5]}))
        await cog.play(self.interaction(10),"hit",expected="123",revision=0)
        self.assertEqual((await self.db.balance(1,10))["wallet"],900)
        async with self.db.pool.acquire() as c:
            self.assertEqual(await c.fetchval("SELECT amount FROM rc_payout_totals WHERE operation_id='123:result'"),0)
            self.assertFalse(await c.fetchval("SELECT 1 FROM rc_blackjack"))

    async def test_poker_full_hand_conserves_credits(self):
        from cogs.poker import Poker
        from discord import app_commands
        cog=Poker(self.bot)
        create=self.interaction(10)
        await cog.create.callback(cog,create,100)
        await cog.join.callback(cog,self.interaction(20),str(create.id))
        await cog.start.callback(cog,self.interaction(10))
        move=app_commands.Choice(name="fold",value="fold")
        act=self.interaction(10)
        await cog.act.callback(cog,act,move,0)
        async with self.db.pool.acquire() as c:
            self.assertEqual(await c.fetchval("SELECT sum(returned) FROM rc_poker_results WHERE guild_id=1"),200)
            self.assertEqual(await c.fetchval("SELECT sum(wallet) FROM rc_accounts WHERE guild_id=1"),2000)
            self.assertEqual(await c.fetchval("SELECT count(*) FROM rc_poker_actions"),1)
            self.assertFalse(await c.fetchval("SELECT 1 FROM rc_poker_tables"))

    async def test_jackpot_refund_commits_even_if_next_action_fails(self):
        from cogs.jackpot import Jackpot
        cog=Jackpot(self.bot)
        old=self.interaction(10)
        await cog.join.callback(cog,old,100)
        async with self.db.pool.acquire() as c:
            await c.execute("UPDATE rc_jackpot_rounds SET expires=now()-interval '1 second'")
        await cog.join.callback(cog,self.interaction(10),1000000)
        self.assertEqual((await self.db.balance(1,10))["wallet"],1000)
        async with self.db.pool.acquire() as c:
            self.assertTrue(await c.fetchval("SELECT settled FROM rc_jackpot_rounds WHERE id=$1",old.id))
            self.assertFalse(await c.fetchval("SELECT 1 FROM rc_jackpot_rounds WHERE NOT settled"))

    async def test_stock_roundtrip_records_realized_basis(self):
        from cogs.stocks import Stocks
        cog=Stocks(self.bot)
        await cog.market.callback(cog,self.interaction(10))
        async with self.db.pool.acquire() as c:
            await c.execute("UPDATE rc_stock_prices SET price=100 WHERE ticker='RST'")
        await cog.trade(self.interaction(10),"RST",3,100,True)
        async with self.db.pool.acquire() as c:
            await c.execute("UPDATE rc_stock_prices SET price=120 WHERE ticker='RST'")
        await cog.trade(self.interaction(10),"RST",2,120,False)
        self.assertEqual((await self.db.balance(1,10))["wallet"],940)
        async with self.db.pool.acquire() as c:
            self.assertEqual(await c.fetchval("SELECT realized_profit FROM rc_stock_trades WHERE NOT buy"),40)
            self.assertEqual(await c.fetchval("SELECT cost_basis FROM rc_shares"),100)

    async def test_actual_bot_setup_hook_on_disposable_database(self):
        from bot import Rockstar
        from cogs import owner
        # Each test owns this schema; never use a deployment DATABASE_URL.
        uri=urlsplit(TEST_URL)
        query=dict(parse_qsl(uri.query))
        query["search_path"]=self.schema
        isolated=urlunsplit((uri.scheme,uri.netloc,uri.path,urlencode(query),uri.fragment))
        with TemporaryDirectory() as temp,patch.dict(os.environ,{"DATABASE_URL":isolated}),patch.object(owner,"DATABASE_PATH",str(Path(temp)/"safety.db")):
            bot=Rockstar()
            bot.tree.sync=AsyncMock(return_value=[])
            async with bot:
                await bot.setup_hook()
                self.assertEqual(len(bot.cogs),25)
                self.assertIsNotNone(bot.get_cog("Economy").db.pool)
                self.assertEqual(len(bot.tree.get_commands()),89)
                bot.tree.sync.assert_awaited_once()
                self.assertEqual((await bot.get_cog("Economy").db.balance(1,999))["wallet"],1000)
