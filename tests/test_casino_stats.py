import os
import unittest
from uuid import uuid4
from utils.casino_stats import summary

class CasinoSummaryTests(unittest.TestCase):
    def test_summary_totals(self):
        rows=[dict(game="dice",played=2,wins=1,losses=1,even=0,stakes=200,returns=600,net=400,biggest_win=500,biggest_loss=100),
              dict(game="rps",played=3,wins=1,losses=1,even=1,stakes=300,returns=300,net=0,biggest_win=100,biggest_loss=100)]
        result=summary(rows)
        self.assertEqual(result["played"],5)
        self.assertEqual(result["net"],400)
        self.assertEqual(result["favorite"],"rps")
        self.assertEqual(result["biggest_win"],500)
        self.assertEqual(result["biggest_loss"],100)
        self.assertEqual(summary([])["favorite"],"None")

TEST_URL=os.getenv("ROCKSTAR_TEST_DATABASE_URL")

@unittest.skipUnless(TEST_URL,"Disposable PostgreSQL test URL not configured")
class CasinoStatsIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import asyncpg
        from utils.database import Database,SCHEMA
        self.schema="rockstar_test_"+uuid4().hex
        self.conn=await asyncpg.connect(TEST_URL)
        await self.conn.execute(f'CREATE SCHEMA "{self.schema}"')
        self.addAsyncCleanup(self.drop)
        await self.conn.execute(f'SET search_path TO "{self.schema}"')
        await self.conn.execute(SCHEMA)
        self.db=Database()

    async def drop(self):
        await self.conn.execute(f'DROP SCHEMA "{self.schema}" CASCADE')
        await self.conn.close()

    async def test_settled_results_exclude_refunds_active_and_foreign_guilds(self):
        from utils.casino_stats import settled_stats,credit_flows,recent_outcomes
        c=self.conn
        async with c.transaction():
            await self.db.change(c,1,10,"a:stake","dice:stake",-100)
            await self.db.payout(c,1,10,"a:result","dice:result",600)
            await self.db.change(c,1,10,"rps:1:stake:10","rps:stake",-100)
            await self.db.payout(c,1,10,"rps:1:refund:10","rps:result",100)
            await self.db.change(c,1,10,"b:stake","blackjack:stake",-100)
            await self.db.change(c,2,10,"c:stake","dice:stake",-100)
            await self.db.payout(c,2,10,"c:result","dice:result",600)
            # One settled jackpot loss is still a completed round even
            # though the loser has no positive result ledger entry.
            await c.execute("CREATE TABLE rc_jackpot_rounds(id BIGINT,guild_id BIGINT,expires TIMESTAMPTZ,settled BOOLEAN,winner BIGINT,pot BIGINT)")
            await c.execute("CREATE TABLE rc_jackpot_entries(round_id BIGINT,user_id BIGINT,amount BIGINT)")
            await c.execute("INSERT INTO rc_jackpot_rounds VALUES(1,1,now(),TRUE,20,200)")
            await c.execute("INSERT INTO rc_jackpot_entries VALUES(1,10,100)")
            await self.db.change(c,1,10,"d:stake","jackpot:stake",-100)
        rows=await settled_stats(c,1,10)
        result=summary(rows)
        self.assertEqual(result["played"],2)
        self.assertEqual(result["net"],400)
        self.assertEqual(result["losses"],1)
        self.assertEqual(len(await recent_outcomes(c,1,10)),2)
        flows={r["game"]:r for r in await credit_flows(c,1,10)}
        self.assertEqual(flows["rpsduel"]["refunds"],100)
        self.assertEqual(flows["blackjack"]["stakes"],100)

    async def test_duels_and_solo_games_are_separate_without_ledger_changes(self):
        from utils.casino_stats import settled_stats,credit_flows
        c=self.conn
        async with c.transaction():
            for op,kind,stake,returned in (
                ("100","coinflip",100,200),
                ("coinflip:101:10","coinflip",100,0),
                ("102","rps",100,100),
            ):
                await self.db.change(c,1,10,op+":stake",kind+":stake",-stake)
                await self.db.payout(c,1,10,op+":result",kind+":result",returned)
            await self.db.change(c,1,10,"rps:103:stake:10","rps:stake",-100)
            await self.db.payout(c,1,10,"rps:103:result:10","rps:result",200)
            await self.db.change(c,1,10,"rps:104:stake:10","rps:stake",-100)
            await self.db.payout(c,1,10,"admincancel:rps:104:10","rps:refund",100)
        rows={r["game"]:r for r in await settled_stats(c,1,10)}
        self.assertEqual(set(rows),{"coinflip","coinflipduel","rps","rpsduel"})
        self.assertEqual({k:r["net"] for k,r in rows.items()},
                         {"coinflip":100,"coinflipduel":-100,"rps":0,"rpsduel":100})
        self.assertEqual(summary(list(rows.values()))["played"],4)
        flow={r["game"]:r for r in await credit_flows(c,1,10)}
        self.assertEqual(flow["rpsduel"]["stakes"],200)
        self.assertEqual(flow["rpsduel"]["refunds"],100)
        self.assertEqual(flow["rps"]["stakes"],100)
