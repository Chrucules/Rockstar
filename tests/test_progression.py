import asyncio
import os
import unittest
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4
from utils.progression import daily_quests, week_start, quest_operation, claim_streak

class ProgressionTests(unittest.TestCase):
    def test_quest_rotation_keeps_original_work_reward(self):
        start=date(2026,12,14)
        rotations=set()
        for i in range(3):
            quests=daily_quests(start+timedelta(days=i))
            self.assertEqual(quests[0],("work","Complete three /work sessions",{"work":3},2500))
            rotations.add(quests[2][0])
        self.assertEqual(len(rotations),3)

    def test_period_keys_are_stable_and_isolated(self):
        day=date(2026,12,16)
        self.assertEqual(week_start(day),date(2026,12,14))
        self.assertEqual(quest_operation("work",1,2,day),"quest:work:1:2:2026-12-16")
        self.assertNotEqual(quest_operation("work",1,2,day),quest_operation("work",2,2,day))
        self.assertNotEqual(quest_operation("work",1,2,day),quest_operation("work",1,2,day+timedelta(days=1)))

    def test_daily_streak_allows_yesterday(self):
        today=date(2026,12,16)
        self.assertEqual(claim_streak([today-timedelta(days=i) for i in [1,2,3]],today),3)
        self.assertEqual(claim_streak([today,today-timedelta(days=2)],today),1)
        self.assertEqual(claim_streak([],today),0)

TEST_URL=os.getenv("ROCKSTAR_TEST_DATABASE_URL")

@unittest.skipUnless(TEST_URL,"Disposable PostgreSQL test URL not configured")
class ProgressionIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import asyncpg
        from utils.database import Database, SCHEMA
        from cogs.rewards_extra import RewardsExtra
        self.schema="rockstar_test_"+uuid4().hex
        self.admin=await asyncpg.connect(TEST_URL)
        await self.admin.execute(f'CREATE SCHEMA "{self.schema}"')
        self.addAsyncCleanup(self.drop_schema)
        self.db=Database()
        self.db.pool=await asyncpg.create_pool(TEST_URL,min_size=1,max_size=3,server_settings={"search_path":self.schema})
        self.addAsyncCleanup(self.db.close)
        async with self.db.pool.acquire() as c:
            await c.execute(SCHEMA)
        self.cog=RewardsExtra(SimpleNamespace(get_cog=lambda _:SimpleNamespace(db=self.db)))

    async def drop_schema(self):
        await self.admin.execute(f'DROP SCHEMA "{self.schema}" CASCADE')
        await self.admin.close()

    async def test_automatic_badges_and_rollback(self):
        async with self.db.pool.acquire() as c,c.transaction():
            await self.db.change(c,1,2,"first","owner:add",999000)
        async with self.db.pool.acquire() as c:
            self.assertTrue(await c.fetchval("SELECT 1 FROM rc_achievements WHERE guild_id=1 AND user_id=2 AND badge='millionaire'"))
        with self.assertRaises(RuntimeError):
            async with self.db.pool.acquire() as c,c.transaction():
                await self.db.change(c,1,3,"rolledback","owner:add",999000)
                raise RuntimeError("abort")
        async with self.db.pool.acquire() as c:
            self.assertFalse(await c.fetchval("SELECT 1 FROM rc_achievements WHERE guild_id=1 AND user_id=3"))

    async def test_work_quest_cannot_claim_twice(self):
        async with self.db.pool.acquire() as c,c.transaction():
            for n in range(3):
                await self.db.change(c,1,2,f"work:{n}","work",1)
        def interaction():
            return SimpleNamespace(guild_id=1,user=SimpleNamespace(id=2),response=SimpleNamespace(defer=AsyncMock()),followup=SimpleNamespace(send=AsyncMock()))
        await asyncio.gather(*(self.cog.quests.callback(self.cog,interaction(),True) for _ in range(2)))
        async with self.db.pool.acquire() as c:
            self.assertEqual(await c.fetchval("SELECT count(*) FROM rc_ledger WHERE guild_id=1 AND user_id=2 AND kind='quest'"),1)
            self.assertEqual(await c.fetchval("SELECT wallet FROM rc_accounts WHERE guild_id=1 AND user_id=2"),3503)
