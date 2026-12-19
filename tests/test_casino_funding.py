"""Regression coverage for the shared wallet-first/bank-second casino funding."""
import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from utils.database import CASINO_STAKES, Database, EconomyError, SCHEMA
from utils.casino_stats import settled_stats, credit_flows
from utils.reconciliation import account_reconciliation

TEST_URL = os.getenv("ROCKSTAR_TEST_DATABASE_URL")


@unittest.skipUnless(TEST_URL, "Disposable PostgreSQL test URL not configured")
class CasinoFundingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import asyncpg
        self.schema = "rockstar_test_" + uuid4().hex
        self.conn = await asyncpg.connect(TEST_URL)
        await self.conn.execute(f'CREATE SCHEMA "{self.schema}"')
        self.addAsyncCleanup(self.drop)
        self.db = Database()
        self.db.pool = await asyncpg.create_pool(
            TEST_URL, min_size=1, max_size=5,
            server_settings={"search_path": self.schema})
        async with self.db.pool.acquire() as c:
            await c.execute(SCHEMA)
        self.bot = SimpleNamespace(get_cog=lambda _: SimpleNamespace(db=self.db))
        self.ids = iter(range(100, 10000))

    async def drop(self):
        await self.db.close()
        await self.conn.execute(f'DROP SCHEMA "{self.schema}" CASCADE')
        await self.conn.close()

    def interaction(self, user):
        return SimpleNamespace(id=next(self.ids), guild_id=1,
            user=SimpleNamespace(id=user), response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()))

    async def bank(self, user, amount=1000):
        await self.db.move(1, user, f"deposit:{user}", amount, True)

    async def assert_stake(self, user, kind, wallet, bank):
        async with self.db.pool.acquire() as c:
            row = await c.fetchrow("SELECT wallet_delta,bank_delta FROM rc_ledger "
                                   "WHERE guild_id=1 AND user_id=$1 AND kind=$2", user, kind)
        self.assertIsNotNone(row, f"Missing {kind} for {user}")
        self.assertEqual(dict(row), {"wallet_delta": -wallet, "bank_delta": -bank})

    async def test_all_stake_types_split_once_and_reconcile(self):
        for user, kind in enumerate(sorted(CASINO_STAKES), 10):
            with self.subTest(kind=kind):
                await self.bank(user, 950)
                async with self.db.pool.acquire() as c, c.transaction():
                    await self.db.stake(c, 1, user, f"{user}:stake", kind, 150)
                self.assertEqual(await self.db.balance(1, user), {"wallet": 0, "bank": 850})
                await self.assert_stake(user, kind, 50, 100)
                with self.assertRaisesRegex(EconomyError, "already processed"):
                    async with self.db.pool.acquire() as c, c.transaction():
                        await self.db.stake(c, 1, user, f"{user}:stake", kind, 150)
                self.assertEqual(await self.db.balance(1, user), {"wallet": 0, "bank": 850})
        async with self.db.pool.acquire() as c:
            self.assertEqual(await account_reconciliation(c, 1), [])

    async def test_bank_only_limit_race_and_true_shortfall(self):
        await self.bank(10)
        async with self.db.pool.acquire() as c:
            await c.execute("INSERT INTO rc_casino_limits(guild_id,user_id,daily_limit) VALUES(1,10,150)")

        async def stake(n):
            async with self.db.pool.acquire() as c, c.transaction():
                await self.db.stake(c, 1, 10, f"{n}:stake", "dice:stake", 100)
        results = await asyncio.gather(stake(1), stake(2), return_exceptions=True)
        denied = [r for r in results if isinstance(r, EconomyError)]
        self.assertEqual(len(denied), 1)
        self.assertIn("Remaining today: 50 RC", str(denied[0]))
        self.assertEqual(await self.db.balance(1, 10), {"wallet": 0, "bank": 900})
        with self.assertRaisesRegex(EconomyError, "Shortfall: 100 RC"):
            async with self.db.pool.acquire() as c, c.transaction():
                await self.db.stake(c, 1, 10, "too-large", "mines:stake", 1000)
        self.assertEqual(await self.db.balance(1, 10), {"wallet": 0, "bank": 900})

    async def test_controls_apply_to_bank_only_wagers(self):
        await self.bank(10)
        cases = [
            ("INSERT INTO rc_account_controls VALUES(1,10,TRUE)", "frozen"),
            ("INSERT INTO rc_economy_controls VALUES(1,TRUE)", "maintenance"),
            ("INSERT INTO rc_casino_settings VALUES(1,FALSE)", "disabled"),
            ("INSERT INTO rc_casino_limits(guild_id,user_id,excluded_until) VALUES(1,10,now()+interval '1 day')", "self-exclusion"),
        ]
        for sql, msg in cases:
            async with self.db.pool.acquire() as c:
                await c.execute(sql)
            with self.assertRaisesRegex(EconomyError, msg):
                async with self.db.pool.acquire() as c,c.transaction():
                    await self.db.stake(c, 1, 10, "blocked", "mines:stake", 100)
            async with self.db.pool.acquire() as c:
                await c.execute("TRUNCATE rc_account_controls,rc_economy_controls,rc_casino_settings,rc_casino_limits")
        self.assertEqual(await self.db.balance(1, 10), {"wallet": 0, "bank": 1000})

    async def test_casino_commands_use_bank_and_settle(self):
        from discord import app_commands
        from cogs.casino import Casino
        from cogs.mines import Mines
        from cogs.blackjack import Blackjack
        from cogs.coinflip_duel import CoinflipDuel
        from cogs.rps_duel import RPSDuel
        from cogs.poker import Poker
        from cogs.jackpot import Jackpot
        from cogs.economy_extras import EconomyExtras

        for user in range(10, 23):
            await self.bank(user)

        solo = Casino(self.bot)
        for user, command, args in (
            (10, solo.coinflip, (100, app_commands.Choice(name="heads", value="heads"))),
            (11, solo.dice, (100, 1)),
            (12, solo.slots, (100,)),
            (13, solo.rps, (app_commands.Choice(name="rock", value="rock"), 100)),
        ):
            await command.callback(solo, self.interaction(user), *args)
            await self.assert_stake(user, command.name+":stake", 0, 100)

        mines = Mines(self.bot)
        started = self.interaction(14)
        await mines.start.callback(mines, started, 100, 1)
        await self.assert_stake(14, "mines:stake", 0, 100)
        await mines.cashout_game(self.interaction(14))
        self.assertEqual(await self.db.balance(1, 14), {"wallet": 100, "bank": 900})

        blackjack = Blackjack(self.bot)
        with patch("cogs.blackjack.deck", return_value=[7,10,1,13]):
            await blackjack.blackjack.callback(blackjack, self.interaction(15), 100)
        await self.assert_stake(15, "blackjack:stake", 0, 100)
        self.assertEqual(await self.db.balance(1, 15), {"wallet": 250, "bank": 900})

        coin = CoinflipDuel(self.bot)
        challenge = self.interaction(16)
        await coin.challenge.callback(coin, challenge, SimpleNamespace(id=17,bot=False,mention="<@17>"), 100)
        await coin.accept.callback(coin, self.interaction(17), str(challenge.id))
        await self.assert_stake(16, "coinflip:stake", 0, 100)
        await self.assert_stake(17, "coinflip:stake", 0, 100)
        balances = [await self.db.balance(1, uid) for uid in (16,17)]
        self.assertEqual(sum(b["wallet"] for b in balances), 200)

        rps = RPSDuel(self.bot)
        challenge = self.interaction(18)
        await rps.challenge.callback(rps, challenge, SimpleNamespace(id=19,bot=False,display_name="player"), 100)
        await rps.accept.callback(rps, self.interaction(19), str(challenge.id))
        await self.assert_stake(18, "rps:stake", 0, 100)
        await self.assert_stake(19, "rps:stake", 0, 100)
        await rps.decline.callback(rps, self.interaction(18), str(challenge.id))
        self.assertEqual(await self.db.balance(1, 18), {"wallet": 100, "bank": 900})

        poker = Poker(self.bot)
        table = self.interaction(20)
        await poker.create.callback(poker, table, 100)
        await poker.join.callback(poker, self.interaction(21), str(table.id))
        await self.assert_stake(20, "poker:buyin", 0, 100)
        await self.assert_stake(21, "poker:buyin", 0, 100)
        await poker.leave.callback(poker, self.interaction(21))
        self.assertEqual(await self.db.balance(1, 21), {"wallet": 100, "bank": 900})

        jackpot = Jackpot(self.bot)
        await jackpot.join.callback(jackpot, self.interaction(22), 100)
        await self.assert_stake(22, "jackpot:stake", 0, 100)
        async with self.db.pool.acquire() as c,c.transaction():
            row = await c.fetchrow("SELECT * FROM rc_jackpot_rounds")
            await jackpot.settle(self.db,c,row)
        self.assertEqual(await self.db.balance(1, 22), {"wallet": 100, "bank": 900})

        async with self.db.pool.acquire() as c:
            stats = await settled_stats(c,1,14)
            flows = await credit_flows(c,1,14)
            self.assertEqual(stats[0]["stakes"],100)
            self.assertEqual(stats[0]["net"],0)
            self.assertEqual(flows[0]["stakes"],100)
            self.assertEqual(await account_reconciliation(c,1),[])
        history = await EconomyExtras(self.bot).casino_rows(self.interaction(14))
        self.assertEqual({r["kind"]: r["amount"] for r in history}, {"mines:stake":-100,"mines:result":100})
