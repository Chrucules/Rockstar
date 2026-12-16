"""PostgreSQL integration tests; use a disposable test database only.

Run: ROCKSTAR_TEST_DATABASE_URL=postgresql://... python -m unittest discover -s tests -p test_shop.py
Each test creates an isolated, uniquely named schema and drops only that schema.
"""
import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

TEST_URL = os.getenv("ROCKSTAR_TEST_DATABASE_URL")

@unittest.skipUnless(TEST_URL, "Disposable PostgreSQL test URL not configured")
class ShopTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import asyncpg
        from cogs.shop import Shop, SCHEMA
        from utils.database import Database, SCHEMA as ECONOMY_SCHEMA

        self.schema = "rockstar_test_" + uuid4().hex
        self.admin = await asyncpg.connect(TEST_URL)
        await self.admin.execute(f'CREATE SCHEMA "{self.schema}"')
        self.addAsyncCleanup(self.drop_schema)
        self.db = Database()
        self.db.pool = await asyncpg.create_pool(
            TEST_URL, min_size=1, max_size=3,
            server_settings={"search_path": self.schema},
        )
        self.addAsyncCleanup(self.db.close)
        async with self.db.pool.acquire() as conn:
            await conn.execute(ECONOMY_SCHEMA)
            await conn.execute(SCHEMA)
            await conn.execute("""INSERT INTO rc_accounts(guild_id,user_id,wallet)
                VALUES(1,10,1000000000),(1,20,5000000),(1,30,5000000)""")
        self.shop = Shop(SimpleNamespace(get_cog=lambda _: SimpleNamespace(db=self.db)))
        self.ids = iter(range(100, 1000))

    async def drop_schema(self):
        await self.admin.execute(f'DROP SCHEMA "{self.schema}" CASCADE')
        await self.admin.close()

    def interaction(self, user):
        return SimpleNamespace(id=next(self.ids),guild_id=1,user=SimpleNamespace(id=user),
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()))

    async def invoke(self, command, user, *args):
        interaction = self.interaction(user)
        await command.callback(self.shop, interaction, *args)
        return interaction

    def choice(self, item):
        from discord import app_commands
        return app_commands.Choice(name=item,value=item)

    def member(self, user):
        return SimpleNamespace(id=user,bot=False,display_name=str(user))

    async def test_serials_are_unique_and_retired(self):
        # Parallel purchases must serialize; no duplicate serial can be issued.
        await asyncio.gather(
            self.invoke(self.shop.buy, 10, self.choice("gold_record")),
            self.invoke(self.shop.buy, 20, self.choice("gold_record")),
        )
        async with self.db.pool.acquire() as conn:
            rows=await conn.fetch("SELECT serial,owner_id FROM rc_collectibles ORDER BY serial")
            self.assertEqual([r["serial"] for r in rows],[1,2])
            owner=rows[0]["owner_id"]
        await self.invoke(self.shop.sell,owner,self.choice("gold_record"),1)
        await self.invoke(self.shop.buy,20,self.choice("gold_record"))
        async with self.db.pool.acquire() as conn:
            rows=await conn.fetch("SELECT serial,owner_id FROM rc_collectibles ORDER BY serial")
            self.assertEqual([r["serial"] for r in rows],[1,2,3])
            self.assertIsNone(rows[0]["owner_id"])

    async def test_limit_applies_to_retired_serials(self):
        async with self.db.pool.acquire() as conn:
            await conn.execute("INSERT INTO rc_collectibles SELECT 1,'founders_star',s,NULL FROM generate_series(1,10) AS s")
            before=await conn.fetchval("SELECT wallet FROM rc_accounts WHERE user_id=10")
        await self.invoke(self.shop.buy,10,self.choice("founders_star"))
        async with self.db.pool.acquire() as conn:
            self.assertEqual(await conn.fetchval("SELECT count(*) FROM rc_collectibles"),10)
            self.assertEqual(await conn.fetchval("SELECT wallet FROM rc_accounts WHERE user_id=10"),before)

    async def test_trade_reservation_and_atomic_acceptance(self):
        async with self.db.pool.acquire() as conn:
            await conn.execute("INSERT INTO rc_inventory VALUES(1,10,'ring',1)")
        offer=await self.invoke(self.shop.trade_offer,10,self.member(20),self.choice("ring"),2000,0)
        await self.invoke(self.shop.gift,10,self.member(30),self.choice("ring"),0)
        await self.invoke(self.shop.trade_accept,30,str(offer.id),2000)
        await self.invoke(self.shop.trade_accept,20,str(offer.id),2001)
        async with self.db.pool.acquire() as conn:
            self.assertEqual(await conn.fetchval("SELECT status FROM rc_item_trades WHERE id=$1",offer.id),"pending")
            self.assertEqual(await conn.fetchval("SELECT quantity FROM rc_inventory WHERE user_id=10"),1)
        await asyncio.gather(*[self.invoke(self.shop.trade_accept,20,str(offer.id),2000) for _ in range(2)])
        async with self.db.pool.acquire() as conn:
            self.assertEqual(await conn.fetchval("SELECT status FROM rc_item_trades WHERE id=$1",offer.id),"accepted")
            self.assertEqual(await conn.fetchval("SELECT quantity FROM rc_inventory WHERE user_id=10"),0)
            self.assertEqual(await conn.fetchval("SELECT quantity FROM rc_inventory WHERE user_id=20"),1)
            self.assertEqual(await conn.fetchval("SELECT wallet FROM rc_accounts WHERE user_id=20"),4998000)
            # Seller started at wallet cap; proceeds must be reserved, not lost.
            self.assertEqual(await conn.fetchval("SELECT amount FROM rc_pending_payouts WHERE operation_id=$1",f"trade:{offer.id}:receive"),2000)

    async def test_expiry_releases_item(self):
        async with self.db.pool.acquire() as conn:
            await conn.execute("INSERT INTO rc_inventory VALUES(1,10,'ring',1)")
        offer=await self.invoke(self.shop.trade_offer,10,self.member(20),self.choice("ring"),2000,0)
        async with self.db.pool.acquire() as conn:
            await conn.execute("UPDATE rc_item_trades SET expires_at=now()-interval '1 second' WHERE id=$1",offer.id)
        await self.invoke(self.shop.gift,10,self.member(30),self.choice("ring"),0)
        await self.invoke(self.shop.trade_accept,20,str(offer.id),2000)
        async with self.db.pool.acquire() as conn:
            self.assertEqual(await conn.fetchval("SELECT quantity FROM rc_inventory WHERE user_id=30"),1)
            self.assertEqual(await conn.fetchval("SELECT wallet FROM rc_accounts WHERE user_id=20"),5000000)

    async def test_unaffordable_trade_rolls_back(self):
        async with self.db.pool.acquire() as conn:
            await conn.execute("INSERT INTO rc_collectibles VALUES(1,'gold_record',1,10)")
        offer=await self.invoke(self.shop.trade_offer,10,self.member(20),self.choice("gold_record"),6000000,1)
        await self.invoke(self.shop.trade_accept,20,str(offer.id),6000000)
        async with self.db.pool.acquire() as conn:
            self.assertEqual(await conn.fetchval("SELECT status FROM rc_item_trades WHERE id=$1",offer.id),"pending")
            self.assertEqual(await conn.fetchval("SELECT owner_id FROM rc_collectibles WHERE serial=1"),10)
            self.assertEqual(await conn.fetchval("SELECT wallet FROM rc_accounts WHERE user_id=20"),5000000)
