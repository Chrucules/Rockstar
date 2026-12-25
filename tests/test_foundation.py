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

    async def test_protection_settings_and_incidents_persist_by_guild(self):
        from dataclasses import replace
        from utils.protection import ProtectionStore, defaults
        store=ProtectionStore(self.db.pool)
        self.assertEqual(await store.initialize(),{})
        self.assertIsNone(await store.bound_guild(123))
        self.assertEqual(await store.bind_guild(123,1),1)
        self.assertEqual(await store.bind_guild(123,2),1)
        self.assertEqual(await ProtectionStore(self.db.pool).bound_guild(123),1)
        settings=replace(defaults("antinuke"),enabled=True,channel_id=123,threshold=4,trusted=(42,43))
        await store.save(1,"antinuke",settings)
        await store.save(1,"antiraid",replace(defaults("antiraid"),enabled=True,channel_id=124))
        await store.save(2,"antinuke",replace(defaults("antinuke"),channel_id=125))
        reloaded=await ProtectionStore(self.db.pool).initialize()
        self.assertEqual(reloaded[1,"antinuke"],settings)
        self.assertTrue(reloaded[1,"antiraid"].enabled)
        self.assertFalse(reloaded[2,"antinuke"].enabled)
        for n in range(101):
            await store.incident(1,"antinuke",f"incident {n}")
        self.assertEqual((await store.recent(1,"antinuke"))[0]["details"],"incident 100")
        self.assertEqual(await store.recent(2,"antinuke"),[])
        async with self.db.pool.acquire() as conn:
            self.assertEqual(await conn.fetchval("SELECT count(*) FROM rc_protection_incidents"),100)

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

    async def test_pay_wallet_and_bank_split_with_ledger_reconciliation(self):
        await self.db.move(1,10,"deposit:10",900,True)
        self.assertEqual(await self.db.pay(1,10,20,"mixed-pay",250),0)
        self.assertEqual(await self.db.balance(1,10),{"wallet":0,"bank":750})
        self.assertEqual(await self.db.balance(1,20),{"wallet":1250,"bank":0})
        self.assertEqual(await self.db.pay(1,10,20,"bank-pay",200),0)
        self.assertEqual(await self.db.balance(1,10),{"wallet":0,"bank":550})
        self.assertEqual(await self.db.balance(1,20),{"wallet":1450,"bank":0})
        from utils.reconciliation import account_reconciliation
        async with self.db.pool.acquire() as c:
            rows=await c.fetch("SELECT wallet_delta,bank_delta FROM rc_ledger WHERE operation_id=ANY($1::text[]) ORDER BY operation_id",["mixed-pay:out","bank-pay:out"])
            self.assertEqual([dict(row) for row in rows],[{"wallet_delta":0,"bank_delta":-200},{"wallet_delta":-100,"bank_delta":-150}])
            self.assertEqual(await account_reconciliation(c,1),[])
        with self.assertRaisesRegex(EconomyError,"Shortfall: 50 RC"):
            await self.db.pay(1,10,20,"too-much",600)
        with self.assertRaisesRegex(EconomyError,"already processed"):
            await self.db.pay(1,10,20,"bank-pay",200)
        self.assertEqual(await self.db.balance(1,10),{"wallet":0,"bank":550})
        self.assertEqual(await self.db.balance(1,20),{"wallet":1450,"bank":0})

    async def test_pay_bank_only_concurrent_and_controls(self):
        await self.db.move(1,10,"deposit:10",1000,True)
        for sql, message in (
            ("INSERT INTO rc_account_controls VALUES(1,10,TRUE)","frozen"),
            ("INSERT INTO rc_economy_controls VALUES(1,TRUE)","maintenance"),
        ):
            async with self.db.pool.acquire() as c:
                await c.execute(sql)
            with self.assertRaisesRegex(EconomyError,message):
                await self.db.pay(1,10,20,"blocked",100)
            self.assertEqual(await self.db.balance(1,10),{"wallet":0,"bank":1000})
            async with self.db.pool.acquire() as c:
                await c.execute("TRUNCATE rc_account_controls,rc_economy_controls")
        results=await asyncio.gather(
            self.db.pay(1,10,20,"concurrent1",750),
            self.db.pay(1,10,30,"concurrent2",750),
            return_exceptions=True)
        denied=[x for x in results if isinstance(x,EconomyError)]
        self.assertEqual(len(denied),1)
        self.assertIn("Shortfall: 500 RC",str(denied[0]))
        self.assertEqual(await self.db.balance(1,10),{"wallet":0,"bank":250})
        self.assertEqual(sum([(await self.db.balance(1,u))["wallet"] for u in (20,30)]),2750)

    async def test_pay_command_and_clear_errors(self):
        from cogs.economy import Economy
        cog=Economy(self.bot)
        cog.db=self.db
        await self.db.move(1,10,"deposit:10",1000,True)
        recipient=SimpleNamespace(id=20,bot=False,mention="<@20>")
        i=self.interaction(10)
        await cog.pay.callback(cog,i,recipient,200)
        self.assert_visibility(i,private=False)
        body=i.followup.send.call_args.kwargs["embed"].description
        self.assertIn("Transferred **200 RC**",body)
        self.assertIn("wallet first, then bank",body)
        self.assertEqual(await self.db.balance(1,10),{"wallet":0,"bank":800})
        i=self.interaction(10)
        await cog.pay.callback(cog,i,recipient,900)
        body=i.followup.send.call_args.kwargs["embed"].description
        self.assertIn("Wallet: 0 RC | Bank: 800 RC",body)
        self.assertIn("Shortfall: 100 RC",body)
        self.assertEqual(await self.db.balance(1,20),{"wallet":1200,"bank":0})

    def assert_visibility(self,i,*,private):
        # Discord fixes first-followup visibility from a deferred acknowledgement,
        # so both must agree; checking only followup.send is not sufficient.
        self.assertIs(i.response.defer.call_args.kwargs.get("ephemeral",False),private)
        self.assertIs(i.followup.send.call_args.kwargs.get("ephemeral",False),private)
        if not private:
            mentions=i.followup.send.call_args.kwargs.get("allowed_mentions")
            self.assertIsNotNone(mentions)
            self.assertFalse(mentions.everyone)
            self.assertFalse(mentions.roles)
            self.assertFalse(mentions.users)

    async def test_regular_economy_commands_are_public_but_private_history_stays_private(self):
        from cogs.economy import Economy
        from cogs.economy_extras import EconomyExtras
        from cogs.rewards_extra import RewardsExtra
        from cogs.achievements import Achievements
        from cogs.businesses import Businesses
        from cogs.casino import Casino
        from cogs.casino_controls import CasinoControls
        from cogs.jackpot import Jackpot
        from cogs.shop import Shop
        from cogs.stocks import Stocks
        from discord import app_commands
        economy=Economy(self.bot)
        economy.db=self.db
        extra=EconomyExtras(self.bot)
        rewards=RewardsExtra(self.bot)
        achievements=Achievements(self.bot)
        business=Businesses(self.bot)
        casino=Casino(self.bot)
        controls=CasinoControls(self.bot)
        jackpot=Jackpot(self.bot)
        shop=Shop(self.bot)
        stocks=Stocks(self.bot)
        cases=[
            (economy,economy.balance,(),False),
            (economy,economy.daily,(),False),
            (economy,economy.weekly,(),False),
            (economy,economy.work,(),False),
            (economy,economy.beg,(),False),
            (economy,economy.deposit,(100,),False),
            (economy,economy.withdraw,(50,),False),
            (economy,economy.claimpayouts,(),False),
            (economy,economy.history,(),True),
            (extra,extra.leaderboard,(),False),
            (extra,extra.networth,(),False),
            (extra,extra.gamblestats,(),False),
            (extra,extra.casinoresults,(False,),False),
            (extra,extra.gamehistory,(),True),
            (rewards,rewards.quests,(False,),False),
            (rewards,rewards.profile,(),True),
            (achievements,achievements.achievements,(),False),
            (business,business.owned,(),False),
            (casino,casino.dice,(10,1),False),
            (controls,controls.dashboard,(),False),
            (controls,controls.limits,(None,),True),
            (jackpot,jackpot.join,(50,),False),
            (shop,shop.shop,(),False),
            (shop,shop.inventory,(1,),False),
            (shop,shop.trade_offers,(1,),True),
            (stocks,stocks.market,(),False),
            (stocks,stocks.history,(),True),
        ]
        for cog,command,args,private in cases:
            with self.subTest(command=command.qualified_name):
                i=self.component_interaction(10)
                i.user.display_name="Player"
                await command.callback(cog,i,*args)
                self.assert_visibility(i,private=private)

    async def test_public_poker_board_and_duels_do_not_reveal_private_choices(self):
        from cogs.poker import Poker
        from cogs.rps_duel import RPSDuel
        from cogs.coinflip_duel import CoinflipDuel
        from discord import app_commands
        poker=Poker(self.bot)
        host=self.interaction(10)
        await poker.create.callback(poker,host,100)
        self.assert_visibility(host,private=False)
        await poker.join.callback(poker,self.interaction(20),str(host.id))
        await poker.start.callback(poker,self.interaction(10))
        private_cards=self.interaction(10)
        await poker.cards.callback(poker,private_cards)
        self.assert_visibility(private_cards,private=True)
        self.assertIn("Your cards:",private_cards.followup.send.call_args.kwargs["embed"].description)
        board=self.interaction(20)
        await poker.board.callback(poker,board)
        self.assert_visibility(board,private=False)
        self.assertNotIn("Your cards:",board.followup.send.call_args.kwargs["embed"].description)
        duel=RPSDuel(self.bot)
        other=SimpleNamespace(id=40,bot=False,display_name="Opponent",mention="<@40>")
        challenge=self.interaction(30)
        await duel.challenge.callback(duel,challenge,other,100)
        self.assert_visibility(challenge,private=False)
        await duel.accept.callback(duel,self.interaction(40),str(challenge.id))
        move=self.interaction(30)
        await duel.move.callback(duel,move,str(challenge.id),app_commands.Choice(name="rock",value="rock"))
        self.assert_visibility(move,private=True)
        result=self.interaction(40)
        await duel.result.callback(duel,result,str(challenge.id))
        self.assert_visibility(result,private=False)
        self.assertEqual(result.followup.send.call_args.kwargs["embed"].description,"Waiting for both moves.")
        # A public multiplayer failure must not expose the other player's
        # balance, daily limit, or private account controls.
        flip=CoinflipDuel(self.bot)
        rejected_challenge=self.interaction(30)
        await flip.challenge.callback(flip,rejected_challenge,other,900)
        await self.db.move(1,30,"bank-test",900,True)
        async with self.db.pool.acquire() as c,c.transaction():
            await self.db.change(c,1,30,"reduce-test","owner:remove",0,-100)
        reject=self.interaction(40)
        await flip.accept.callback(flip,reject,str(rejected_challenge.id))
        self.assert_visibility(reject,private=False)
        message=reject.followup.send.call_args.kwargs["embed"].description
        self.assertIn("Both players must have enough",message)
        self.assertNotIn("Wallet:",message)
        self.assertNotIn("Bank:",message)
        self.assertNotIn("Shortfall:",message)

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
        import config
        # Each test owns this schema; never use a deployment DATABASE_URL.
        uri=urlsplit(TEST_URL)
        query=dict(parse_qsl(uri.query))
        query["search_path"]=self.schema
        isolated=urlunsplit((uri.scheme,uri.netloc,uri.path,urlencode(query),uri.fragment))
        with TemporaryDirectory() as temp,patch.dict(os.environ,{"DATABASE_URL":isolated}),patch.object(owner,"DATABASE_PATH",str(Path(temp)/"safety.db")),patch.object(config,"TEST_GUILD_ID",None):
            bot=Rockstar()
            bot.tree.sync=AsyncMock(return_value=[])
            async with bot:
                await bot.setup_hook()
                self.assertEqual(len(bot.cogs),27)
                self.assertIsNotNone(bot.get_cog("Protection"))
                self.assertIsNone(bot.get_cog("Music"))
                from cogs.giveaways import GiveawayView
                self.assertTrue(any(isinstance(v,GiveawayView) and v.is_persistent() for v in bot.persistent_views))
                self.assertIsNotNone(bot.get_cog("Economy").db.pool)
                # /afk was added to the deployed branch without updating this baseline.
                self.assertEqual(len(bot.tree.get_commands()),100)
                for name in ("afk","blackjack","pay"):
                    self.assertIsNotNone(bot.tree.get_command(name))
                self.assertIsNone(bot.tree.get_command("antiraid"))
                self.assertIsNone(bot.tree.get_command("antinuke"))
                self.assertIsNone(bot.tree.get_command("music"))
                self.assertIsNone(bot.tree.get_command("play"))
                bot.tree.sync.assert_awaited_once_with()
                self.assertEqual((await bot.get_cog("Economy").db.balance(1,999))["wallet"],1000)

    async def test_safety_snapshot_survives_restart_and_stale_sqlite_is_not_reimported(self):
        import aiosqlite
        from utils.safety_store import SafetyStore
        with TemporaryDirectory() as temp:
            path=Path(temp)/"legacy.db"
            async with aiosqlite.connect(path) as legacy:
                await legacy.executescript("""
                    CREATE TABLE safety_state(guild_id INTEGER PRIMARY KEY, enabled INTEGER);
                    CREATE TABLE safety_members(guild_id INTEGER, member_id INTEGER, role_ids TEXT);
                    CREATE TABLE safety_channels(guild_id INTEGER, channel_id INTEGER, overwrites TEXT);
                    INSERT INTO safety_state VALUES(1,1),(2,0);
                    INSERT INTO safety_members VALUES(1,10,'[123]');
                    INSERT INTO safety_channels VALUES(1,11,'[]');
                """)
                await legacy.commit()
            original=path.read_bytes()
            store=SafetyStore(self.db.pool)
            await store.initialize(path)
            saved=await store.read(1)
            self.assertEqual(saved[1:], ([[10,"[123]"]],[[11,"[]"]]))
            self.assertFalse(await store.enabled(2))
            self.assertIsNone(await store.save(1,[],[]))
            self.assertFalse(await store.clear(1,"wrong-generation"))
            restarted=SafetyStore(self.db.pool)
            await restarted.initialize(path)
            self.assertEqual(await restarted.read(1),saved)
            self.assertTrue(await restarted.clear(1,saved[0]))
            await restarted.initialize(path)
            self.assertFalse(await restarted.any_enabled())
            self.assertEqual(path.read_bytes(),original)

    async def test_safety_restoration_retains_backup_when_hierarchy_blocks_role(self):
        from cogs.owner import Owner
        from utils.safety_store import SafetyStore
        from unittest.mock import MagicMock
        import discord
        import config
        role=MagicMock(id=123,managed=False)
        role.__lt__.return_value=False
        member=SimpleNamespace(id=10,roles=[],add_roles=AsyncMock())
        guild=SimpleNamespace(
            id=1,owner_id=11,me=SimpleNamespace(top_role=object()),
            get_member=lambda _:member,get_role=lambda _:role,
            get_channel=lambda _:None,
        )
        owner=Owner(SimpleNamespace(user=SimpleNamespace(id=12)))
        owner.safety_store=SafetyStore(self.db.pool)
        with TemporaryDirectory() as temp,patch.object(config,"SAFETY_MODE",True):
            await owner.safety_store.initialize(Path(temp)/"absent.db")
            generation=await owner.safety_store.save(1,[(10,"[123]")],[])
            self.assertTrue(generation)
            worked,_=await owner.disable_safety(guild)
            self.assertFalse(worked)
            self.assertTrue(await owner.safety_store.enabled(1))
            member.add_roles.assert_not_awaited()
            role.__lt__.return_value=True
            worked,_=await owner.disable_safety(guild)
            self.assertTrue(worked)
            member.add_roles.assert_awaited_once_with(role,reason="Rockstar safety mode disabled")
            self.assertFalse(await owner.safety_store.enabled(1))

    async def test_safety_snapshot_saved_before_discord_changes(self):
        from cogs.owner import Owner
        from utils.safety_store import SafetyStore
        from unittest.mock import MagicMock
        import config
        role=MagicMock(id=123,managed=False)
        role.__lt__.return_value=True
        default=SimpleNamespace(id=1)
        member=SimpleNamespace(id=10,roles=[role],remove_roles=AsyncMock())
        guild=SimpleNamespace(id=1,owner_id=11,members=[member],channels=[],
            default_role=default,me=SimpleNamespace(top_role=object()))
        owner=Owner(SimpleNamespace(user=SimpleNamespace(id=12)))
        owner.safety_store=SafetyStore(self.db.pool)
        async def check_saved(*args,**kwargs):
            self.assertTrue(await owner.safety_store.enabled(1))
            self.assertEqual((await owner.safety_store.read(1))[1],[[10,"[123]"]])
        member.remove_roles.side_effect=check_saved
        with TemporaryDirectory() as temp,patch.object(config,"SAFETY_MODE",False):
            await owner.safety_store.initialize(Path(temp)/"absent.db")
            worked,_=await owner.enable_safety(guild)
            self.assertTrue(worked)
            self.assertTrue(config.SAFETY_MODE)
            member.remove_roles.assert_awaited_once()
            self.assertFalse((await owner.enable_safety(guild))[0])

    async def test_rps_duel_moves_settle_once_and_expiry_refunds(self):
        from cogs.rps_duel import RPSDuel
        from discord import app_commands
        cog=RPSDuel(self.bot)
        other=SimpleNamespace(id=20,bot=False,display_name="opponent")
        match=self.interaction(10)
        await cog.challenge.callback(cog,match,other,100)
        await asyncio.gather(*(cog.accept.callback(cog,self.interaction(20),str(match.id)) for _ in range(2)))
        self.assertEqual((await self.db.balance(1,10))["wallet"],900)
        self.assertEqual((await self.db.balance(1,20))["wallet"],900)
        paper=app_commands.Choice(name="paper",value="paper")
        rock=app_commands.Choice(name="rock",value="rock")
        await asyncio.gather(cog.move.callback(cog,self.interaction(10),str(match.id),paper),
                             cog.move.callback(cog,self.interaction(20),str(match.id),rock))
        await cog.move.callback(cog,self.interaction(20),str(match.id),paper)
        self.assertEqual((await self.db.balance(1,10))["wallet"],1100)
        self.assertEqual((await self.db.balance(1,20))["wallet"],900)
        expiring=self.interaction(10)
        await cog.challenge.callback(cog,expiring,other,200)
        await cog.accept.callback(cog,self.interaction(20),str(expiring.id))
        async with self.db.pool.acquire() as c:
            await c.execute("UPDATE rc_rps_duels SET expires=now()-interval '1 second' WHERE id=$1",expiring.id)
        await cog.move.callback(cog,self.interaction(10),str(expiring.id),rock)
        self.assertEqual((await self.db.balance(1,10))["wallet"],1100)
        self.assertEqual((await self.db.balance(1,20))["wallet"],900)

    async def test_coinflip_duel_atomic_both_accounts_and_duplicate_accept(self):
        from cogs.coinflip_duel import CoinflipDuel
        cog=CoinflipDuel(self.bot)
        opponent=SimpleNamespace(id=20,bot=False,mention="<@20>")
        first=self.interaction(10)
        await cog.challenge.callback(cog,first,opponent,100)
        with patch("cogs.coinflip_duel.secrets.choice",return_value=20):
            await asyncio.gather(*(cog.accept.callback(cog,self.interaction(20),str(first.id)) for _ in range(3)))
        self.assertEqual((await self.db.balance(1,10))["wallet"],900)
        self.assertEqual((await self.db.balance(1,20))["wallet"],1100)
        insufficient=self.interaction(10)
        await cog.challenge.callback(cog,insufficient,opponent,1000)
        await cog.accept.callback(cog,self.interaction(20),str(insufficient.id))
        self.assertEqual((await self.db.balance(1,20))["wallet"],1100)
        async with self.db.pool.acquire() as c:
            self.assertEqual(await c.fetchval("SELECT status FROM rc_coinflip_duels WHERE id=$1",insufficient.id),"pending")
            await c.execute("UPDATE rc_coinflip_duels SET expires=now()-interval '1 second' WHERE id=$1",insufficient.id)
        await cog.accept.callback(cog,self.interaction(20),str(insufficient.id))
        async with self.db.pool.acquire() as c:
            self.assertEqual(await c.fetchval("SELECT status FROM rc_coinflip_duels WHERE id=$1",insufficient.id),"expired")

    async def test_mines_stale_button_and_double_cashout(self):
        from cogs.mines import Mines
        cog=Mines(self.bot)
        i=self.interaction(10)
        await cog.start.callback(cog,i,100,1)
        async with self.db.pool.acquire() as c:
            await c.execute("UPDATE rc_mines SET bombs=ARRAY[25]")
        await cog.reveal_tile(self.interaction(10),1,str(i.id),0)
        await cog.reveal_tile(self.interaction(10),2,str(i.id),0)
        async with self.db.pool.acquire() as c:
            self.assertEqual(await c.fetchval("SELECT revealed FROM rc_mines"),[1])
        expected=100*97*25//(100*24)
        await asyncio.gather(*(cog.cashout_game(self.interaction(10),str(i.id),1) for _ in range(3)))
        self.assertEqual((await self.db.balance(1,10))["wallet"],900+expected)
        async with self.db.pool.acquire() as c:
            self.assertEqual(await c.fetchval("SELECT amount FROM rc_payout_totals WHERE operation_id=$1",str(i.id)+":result"),expected)
            self.assertFalse(await c.fetchval("SELECT 1 FROM rc_mines"))

    def component_interaction(self,user):
        """Model discord.py's distinction between SEND and EDIT."""
        import discord
        i=self.interaction(user)
        def message():
            return SimpleNamespace(edit=AsyncMock(side_effect=lambda **kw: message()))
        async def send(*args,**kwargs):
            if "view" in kwargs and not isinstance(kwargs["view"],discord.ui.View):
                raise TypeError("Webhook.send requires a View, not None")
            return message()
        i.followup.send=AsyncMock(side_effect=send)
        i.edit_original_response=AsyncMock(side_effect=lambda **kw: message())
        i.response.send_message=AsyncMock()
        return i

    async def test_blackjack_real_button_callbacks_update_and_finish(self):
        from cogs.blackjack import Blackjack
        cog=Blackjack(self.bot)
        start=self.component_interaction(10)
        # Player 10+2, dealer 10+7; hit 8 -> 20; stand wins.
        with patch("cogs.blackjack.deck",return_value=[8,7,10,2,10]):
            await cog.blackjack.callback(cog,start,100)
        self.assert_visibility(start,private=False)
        initial=start.followup.send.call_args.kwargs["embed"].description
        self.assertIn("**Your total: 12**",initial)
        self.assertIn("**Dealer cards:** 10 · ?",initial)
        self.assertIn("**Dealer visible total: 10**",initial)
        view=start.followup.send.call_args.kwargs["view"]
        hit=next(b for b in view.children if b.label=="Hit")
        wrong=self.component_interaction(20)
        self.assertFalse(await view.interaction_check(wrong))
        self.assertTrue(wrong.response.send_message.call_args.kwargs["ephemeral"])
        pressed=self.component_interaction(10)
        await hit.callback(pressed)
        pressed.response.defer.assert_awaited_once_with(ephemeral=False,thinking=False)
        new_view=pressed.edit_original_response.call_args.kwargs["view"]
        self.assertIn("**Your total: 20**",pressed.edit_original_response.call_args.kwargs["embed"].description)
        self.assertTrue(view.is_finished())
        stale=self.component_interaction(10)
        await hit.callback(stale)
        self.assertIn("outdated",stale.followup.send.call_args.kwargs["embed"].description)
        self.assertTrue(stale.followup.send.call_args.kwargs["ephemeral"])
        stale.edit_original_response.assert_not_awaited()
        stand=self.component_interaction(10)
        await next(b for b in new_view.children if b.label=="Stand").callback(stand)
        self.assertIsNone(stand.edit_original_response.call_args.kwargs["view"])
        settled=stand.edit_original_response.call_args.kwargs["embed"].description
        self.assertIn("You win!",settled)
        self.assertIn("**Your total: 20**",settled)
        self.assertIn("**Dealer total: 17**",settled)
        self.assertIn("**Return:** 200 RC",settled)
        self.assertNotIn("· ?",settled)
        self.assertEqual((await self.db.balance(1,10))["wallet"],1100)
        again=self.component_interaction(10)
        await next(b for b in new_view.children if b.label=="Stand").callback(again)
        self.assertIn("No active",again.followup.send.call_args.kwargs["embed"].description)
        self.assertEqual((await self.db.balance(1,10))["wallet"],1100)

    async def test_blackjack_natural_and_insufficient_funds_send_without_view(self):
        from cogs.blackjack import Blackjack
        cog=Blackjack(self.bot)
        natural=self.component_interaction(10)
        with patch("cogs.blackjack.deck",return_value=[7,10,1,13]):
            await cog.blackjack.callback(cog,natural,100)
        self.assertNotIn("view",natural.followup.send.call_args.kwargs)
        self.assertIn("250 RC",natural.followup.send.call_args.kwargs["embed"].description)
        rejected=self.component_interaction(10)
        await cog.blackjack.callback(cog,rejected,1000000)
        self.assertNotIn("view",rejected.followup.send.call_args.kwargs)
        self.assertIn("Insufficient funds",rejected.followup.send.call_args.kwargs["embed"].description)

    async def test_mines_real_callbacks_refresh_cashout_and_remove_boards(self):
        from cogs.mines import Mines
        cog=Mines(self.bot)
        start=self.component_interaction(10)
        await cog.start.callback(cog,start,100,1)
        start.response.defer.assert_awaited_once_with(ephemeral=False,thinking=True)
        self.assertTrue(all(call.kwargs["ephemeral"] is False for call in start.followup.send.call_args_list))
        board,cash=[call.kwargs["view"] for call in start.followup.send.call_args_list]
        self.assertEqual(len(board.children),25)
        async with self.db.pool.acquire() as c:
            await c.execute("UPDATE rc_mines SET bombs=ARRAY[25]")
        old_cash_message=cash.message
        other=self.component_interaction(20)
        await board.children[0].callback(other)
        other.response.send_message.assert_awaited_once_with("Not your game.",ephemeral=True)
        reveal=self.component_interaction(10)
        await board.children[0].callback(reveal)
        refreshed=reveal.edit_original_response.call_args.kwargs["view"]
        self.assertTrue(refreshed.children[0].disabled)
        self.assertTrue(board.is_finished())
        self.assertTrue(cash.is_finished())
        self.assertIs(old_cash_message.edit.call_args.kwargs["view"],refreshed.partner)
        stale=self.component_interaction(10)
        await cash.children[0].callback(stale)
        self.assertIn("Outdated",stale.followup.send.call_args.kwargs["embed"].description)
        self.assertTrue(stale.followup.send.call_args.kwargs["ephemeral"])
        cashout=self.component_interaction(10)
        await refreshed.partner.children[0].callback(cashout)
        self.assertIsNone(cashout.edit_original_response.call_args.kwargs["view"])
        self.assertIn("Cashed out",cashout.edit_original_response.call_args.kwargs["embed"].description)
        self.assertIsNone(refreshed.message.edit.call_args.kwargs["view"])
        self.assertTrue(refreshed.is_finished())
        self.assertEqual((await self.db.balance(1,10))["wallet"],1001)

    async def test_mines_bomb_and_missing_board_send_result(self):
        from cogs.mines import Mines
        cog=Mines(self.bot)
        start=self.component_interaction(10)
        await cog.start.callback(cog,start,100,1)
        board=start.followup.send.call_args_list[0].kwargs["view"]
        async with self.db.pool.acquire() as c:
            await c.execute("UPDATE rc_mines SET bombs=ARRAY[1]")
        hit=self.component_interaction(10)
        await board.children[0].callback(hit)
        self.assertIsNone(hit.edit_original_response.call_args.kwargs["view"])
        self.assertIn("Mine hit",hit.edit_original_response.call_args.kwargs["embed"].description)
        self.assertEqual((await self.db.balance(1,10))["wallet"],900)
        missing=self.component_interaction(10)
        await cog.status.callback(cog,missing)
        self.assertNotIn("view",missing.followup.send.call_args.kwargs)
        self.assertIn("No active game",missing.followup.send.call_args.kwargs["embed"].description)

    async def test_instant_game_replayed_interactions_do_not_award_twice(self):
        from cogs.casino import Casino
        from discord import app_commands
        cog=Casino(self.bot)
        i=self.interaction(10)
        with patch("cogs.casino.secrets.choice",return_value="heads"):
            await asyncio.gather(*(cog.coinflip.callback(cog,i,100,app_commands.Choice(name="heads",value="heads")) for _ in range(3)))
        self.assertEqual((await self.db.balance(1,10))["wallet"],1100)
        j=self.interaction(10)
        with patch("cogs.casino.secrets.randbelow",return_value=2):
            await cog.dice.callback(cog,j,100,3)
            await cog.dice.callback(cog,j,100,3)
        self.assertEqual((await self.db.balance(1,10))["wallet"],1600)
        k=self.interaction(10)
        with patch("cogs.casino.secrets.randbelow",return_value=0):
            await cog.slots.callback(cog,k,100)
            await cog.slots.callback(cog,k,100)
        self.assertEqual((await self.db.balance(1,10))["wallet"],1800)
        m=self.interaction(10)
        with patch("cogs.casino.secrets.randbelow",return_value=0):
            await cog.rps.callback(cog,m,app_commands.Choice(name="paper",value="paper"),100)
            await cog.rps.callback(cog,m,app_commands.Choice(name="paper",value="paper"),100)
        self.assertEqual((await self.db.balance(1,10))["wallet"],1900)

    async def test_channel_lock_restores_original_permission_after_restart(self):
        from cogs.moderation import Moderation
        import discord
        state=discord.PermissionOverwrite(view_channel=True)
        role=object()
        guild=SimpleNamespace(id=1,default_role=role)
        def current(_role):
            return discord.PermissionOverwrite.from_pair(*state.pair())
        async def update(_role,*,overwrite,reason):
            nonlocal state
            state=overwrite if overwrite is not None else discord.PermissionOverwrite()
        channel=SimpleNamespace(id=55,guild=guild,overwrites_for=current,
                                set_permissions=AsyncMock(side_effect=update))
        def interaction():
            i=self.interaction(10)
            i.guild=guild
            i.channel=channel
            return i
        before=Moderation(self.bot)
        await before.cog_load()
        await before.lock.callback(before,interaction())
        self.assertIs(state.send_messages,False)
        await before.lock.callback(before,interaction())
        async with self.db.pool.acquire() as c:
            row=await c.fetchrow("SELECT previous_send,active FROM rc_channel_locks WHERE channel_id=55")
            self.assertIsNone(row["previous_send"])
            self.assertTrue(row["active"])
        restarted=Moderation(self.bot)
        await restarted.cog_load()
        await restarted.unlock.callback(restarted,interaction())
        self.assertIsNone(state.send_messages)
        self.assertTrue(state.view_channel)
        # A repeated unlock must not turn inherited permission into explicit allow.
        await restarted.unlock.callback(restarted,interaction())
        self.assertIsNone(state.send_messages)
        self.assertEqual(channel.set_permissions.await_count,3)
        # A new lock cycle should capture a new starting permission.
        state.send_messages=True
        await restarted.lock.callback(restarted,interaction())
        await restarted.unlock.callback(restarted,interaction())
        self.assertIs(state.send_messages,True)
        await restarted.on_guild_channel_delete(channel)
        async with self.db.pool.acquire() as c:
            self.assertFalse(await c.fetchval("SELECT 1 FROM rc_channel_locks WHERE channel_id=55"))

    async def test_channel_lock_keeps_backup_if_discord_rejects_restore(self):
        from cogs.moderation import Moderation
        import discord
        guild=SimpleNamespace(id=1,default_role=object())
        channel=SimpleNamespace(id=55,guild=guild,overwrites_for=lambda _:discord.PermissionOverwrite(send_messages=None),
                                set_permissions=AsyncMock())
        def interaction():
            i=self.interaction(10)
            i.guild=guild
            i.channel=channel
            return i
        cog=Moderation(self.bot)
        await cog.cog_load()
        await cog.lock.callback(cog,interaction())
        channel.set_permissions.side_effect=discord.Forbidden(SimpleNamespace(status=403,reason="Forbidden"),"test")
        await cog.unlock.callback(cog,interaction())
        async with self.db.pool.acquire() as c:
            self.assertTrue(await c.fetchval("SELECT active FROM rc_channel_locks WHERE channel_id=55"))
        channel.set_permissions.side_effect=None
        await cog.unlock.callback(cog,interaction())
        async with self.db.pool.acquire() as c:
            self.assertFalse(await c.fetchval("SELECT active FROM rc_channel_locks WHERE channel_id=55"))

    async def test_autorole_persists_and_is_guild_scoped(self):
        from cogs.moderation import Moderation
        from unittest.mock import MagicMock
        import discord
        role=MagicMock(id=99,managed=False,permissions=discord.Permissions.none(),mention="<@&99>")
        role.is_default.return_value=False
        role.__ge__.return_value=False
        guild=SimpleNamespace(id=1,owner_id=10,
            me=SimpleNamespace(guild_permissions=discord.Permissions(manage_roles=True),top_role=object()),
            get_role=lambda id:role if id==99 else None)
        setting=Moderation(self.bot)
        await setting.cog_load()
        i=self.interaction(10)
        i.guild=guild
        await setting.autorole.callback(setting,i,role)
        new=Moderation(self.bot)
        await new.cog_load()
        member=SimpleNamespace(guild=guild,add_roles=AsyncMock())
        await new.on_member_join(member)
        member.add_roles.assert_awaited_once_with(role,reason="Rockstar autorole")
        member.guild=SimpleNamespace(id=2)
        member.add_roles.reset_mock()
        await new.on_member_join(member)
        member.add_roles.assert_not_awaited()
        await new.removeautorole.callback(new,i)
        member.guild=guild
        await new.on_member_join(member)
        member.add_roles.assert_not_awaited()

    async def test_ragebait_message_and_nickname_recovery_after_restart(self):
        import discord
        from cogs.moderation import Moderation
        perms=discord.Permissions(moderate_members=True,manage_messages=True,manage_nicknames=True)
        guild=SimpleNamespace(id=1,owner_id=999,
            me=SimpleNamespace(top_role=100,guild_permissions=perms))
        moderator=SimpleNamespace(id=10,guild=guild,top_role=50,guild_permissions=perms)
        member=SimpleNamespace(id=71,guild=guild,top_role=10,guild_permissions=discord.Permissions.none(),
            bot=False,nick=None,display_name="Rockstar",is_timed_out=lambda:False,timeout=AsyncMock())
        async def change_nick(*,nick,reason):
            member.nick=nick
        member.edit=AsyncMock(side_effect=change_nick)
        guild.get_member=lambda uid:{10:moderator,71:member}.get(uid)
        guild.fetch_member=AsyncMock(side_effect=guild.get_member)
        self.bot.get_guild=lambda gid:guild if gid==1 else None
        channel=SimpleNamespace(permissions_for=lambda actor:actor.guild_permissions)
        def interaction():
            i=self.interaction(10)
            i.user=moderator
            i.guild=guild
            i.response.send_message=AsyncMock()
            return i
        def message(author=member, in_guild=guild):
            return SimpleNamespace(guild=in_guild,author=author,channel=channel,content="hello",delete=AsyncMock())
        before=Moderation(self.bot)
        await before.cog_load()
        self.addCleanup(before.cog_unload)
        activated=interaction()
        await before.ragebait.callback(before,activated,member)
        self.assertRegex(member.nick,r"^[asdfghjkl]{14}$")
        self.assertIn("Verified server nickname",activated.followup.send.call_args.kwargs["embed"].description)
        scrambled=member.nick
        self.assertTrue(before.ragebait_sessions[1,71].active)
        # Do not replace the original nickname backup on repeated activation.
        await before.ragebait.callback(before,interaction(),member)
        self.assertEqual(member.edit.await_count,1)
        # An explicit retry repairs a nickname that reverted to its original state.
        member.nick=None
        await before.ragebait.callback(before,interaction(),member)
        self.assertEqual(member.nick,scrambled)
        self.assertIsNone(before.ragebait_sessions[1,71].original_nick)
        before.cog_unload()
        restarted=Moderation(self.bot)
        await restarted.cog_load()
        self.addCleanup(restarted.cog_unload)
        self.assertFalse(restarted.ragebait_tasks)
        self.assertEqual(restarted.ragebait_sessions[1,71].scrambled_nick,scrambled)
        self.assertIsNone(restarted.ragebait_sessions[1,71].original_nick)
        # On reconnect, a refused timeout must not disable message moderation.
        member.timeout.side_effect=discord.Forbidden(SimpleNamespace(status=403,reason="Forbidden"),"test")
        await restarted.on_ready()
        await restarted.ragebait_tasks[1,71]
        self.assertNotIn((1,71),restarted.ragebait_tasks)
        self.assertTrue(restarted.ragebait_sessions[1,71].active)
        member.timeout.side_effect=None
        target_msg=message()
        await restarted.on_message(target_msg)
        target_msg.delete.assert_awaited_once()
        for excluded in (message(in_guild=SimpleNamespace(id=2)),message(in_guild=None),
                         message(author=SimpleNamespace(id=72,bot=False)),message(author=SimpleNamespace(id=71,bot=True))):
            await restarted.on_message(excluded)
            excluded.delete.assert_not_awaited()
        # A lost moderator permission or channel override prevents deletion.
        moderator.guild_permissions=discord.Permissions(moderate_members=True)
        blocked=message()
        await restarted.on_message(blocked)
        blocked.delete.assert_not_awaited()
        moderator.guild_permissions=perms
        blocked.channel=SimpleNamespace(permissions_for=lambda _:discord.Permissions.none())
        await restarted.on_message(blocked)
        blocked.delete.assert_not_awaited()
        # A failed restoration still stops the session, and keeps the backup for retry.
        member.edit.side_effect=discord.Forbidden(SimpleNamespace(status=403,reason="Forbidden"),"test")
        await restarted.unragebait.callback(restarted,interaction(),member)
        self.assertFalse(restarted.ragebait_sessions[1,71].active)
        after=message()
        await restarted.on_message(after)
        after.delete.assert_not_awaited()
        async with self.db.pool.acquire() as c:
            self.assertFalse(await c.fetchval("SELECT active FROM rc_ragebait WHERE member_id=71"))
        member.edit.side_effect=change_nick
        # Slash-command member data may be stale; restore the fresh guild member.
        stale_member=SimpleNamespace(**vars(member))
        stale_member.nick=None
        await restarted.unragebait.callback(restarted,interaction(),stale_member)
        self.assertIsNone(member.nick)
        self.assertNotIn((1,71),restarted.ragebait_sessions)
        # A later unrelated nickname edit is not overwritten on deactivation.
        member.nick="New nickname"
        member.display_name=member.nick
        await restarted.ragebait.callback(restarted,interaction(),member)
        member.nick="Moderator-approved replacement"
        await restarted.unragebait.callback(restarted,interaction(),member)
        self.assertEqual(member.nick,"Moderator-approved replacement")
        # Discord returning success without applying the nickname must not be reported as success.
        member.edit.side_effect=None
        not_applied=interaction()
        await restarted.ragebait.callback(restarted,not_applied,member)
        self.assertIn("did not retain",not_applied.followup.send.call_args.kwargs["embed"].description)
        self.assertFalse(restarted.ragebait_sessions[1,71].active)
        await restarted.unragebait.callback(restarted,interaction(),member)
        async with self.db.pool.acquire() as c:
            self.assertEqual(await c.fetchval("SELECT count(*) FROM rc_ragebait"),0)

    async def test_persistent_games_recover_after_database_pool_reopen(self):
        from cogs.blackjack import Blackjack
        from cogs.mines import Mines
        from cogs.poker import Poker
        from cogs.jackpot import Jackpot
        from utils.database import Database
        i=self.interaction(10)
        bj=Blackjack(self.bot)
        # Deterministic ordinary blackjack hand: player 18, dealer 17.
        with patch("cogs.blackjack.deck",return_value=[5,7,10,8,10]):
            await bj.play(i,"start",100)
        mines=self.interaction(20)
        await Mines(self.bot).start.callback(Mines(self.bot),mines,100,1)
        poker=self.interaction(30)
        p=Poker(self.bot)
        await p.create.callback(p,poker,100)
        j=Jackpot(self.bot)
        jackpot=self.interaction(40)
        await j.join.callback(j,jackpot,100)
        await j.join.callback(j,self.interaction(50),200)
        self.assertEqual((await self.db.balance(1,10))["wallet"],900)
        # Close the original pool completely and create a fresh Database.
        await self.db.close()
        uri=urlsplit(TEST_URL)
        query=dict(parse_qsl(uri.query))
        query["search_path"]=self.schema
        isolated=urlunsplit((uri.scheme,uri.netloc,uri.path,urlencode(query),uri.fragment))
        self.db=Database()
        self.addAsyncCleanup(self.db.close)
        with patch.dict(os.environ,{"DATABASE_URL":isolated}):
            await self.db.open()
        # New cog objects have no in-memory state from the previous instance.
        await Blackjack(self.bot).play(self.interaction(10),"stand",expected=str(i.id),revision=0)
        await Mines(self.bot).cashout_game(self.interaction(20),str(mines.id),0)
        async with self.db.pool.acquire() as c:
            await c.execute("UPDATE rc_poker_tables SET expires=now()-interval '1 second'")
            await c.execute("UPDATE rc_jackpot_rounds SET expires=now()-interval '1 second'")
        # Invoke the actual scheduled cleanup callbacks on the reloaded cogs.
        new_p=Poker(self.bot)
        new_j=Jackpot(self.bot)
        await new_p.expire_tables.coro(new_p)
        with patch("cogs.jackpot.secrets.randbelow",return_value=0):
            await new_j.expire.coro(new_j)
            await new_j.expire.coro(new_j)
        self.assertEqual((await self.db.balance(1,10))["wallet"],1100)
        self.assertEqual((await self.db.balance(1,20))["wallet"],1000)
        self.assertEqual((await self.db.balance(1,30))["wallet"],1000)
        self.assertEqual((await self.db.balance(1,40))["wallet"],1200)
        self.assertEqual((await self.db.balance(1,50))["wallet"],800)
        async with self.db.pool.acquire() as c:
            from utils.reconciliation import account_reconciliation
            self.assertEqual(await account_reconciliation(c,1),[])
            self.assertFalse(await c.fetchval("SELECT 1 FROM rc_poker_tables"))
            self.assertFalse(await c.fetchval("SELECT 1 FROM rc_jackpot_rounds WHERE NOT settled"))

    async def test_business_lifecycle_and_concurrent_collection(self):
        from cogs.businesses import Businesses
        from discord import app_commands
        b=Businesses(self.bot)
        kind=app_commands.Choice(name="lemonade",value="lemonade")
        async with self.db.pool.acquire() as c,c.transaction():
            await self.db.change(c,1,10,"fund-test","owner:add",10000)
        await b.buy.callback(b,self.interaction(10),kind)
        await b.buy.callback(b,self.interaction(10),kind)
        self.assertEqual((await self.db.balance(1,10))["wallet"],6000)
        async with self.db.pool.acquire() as c:
            await c.execute("UPDATE rc_businesses SET collected_at=now()-interval '8 days'")
        await asyncio.gather(*(b.collect.callback(b,self.interaction(10)) for _ in range(3)))
        self.assertEqual((await self.db.balance(1,10))["wallet"],7750)
        await b.upgrade.callback(b,self.interaction(10),kind)
        self.assertEqual((await self.db.balance(1,10))["wallet"],5250)
        await b.rename.callback(b,self.interaction(10),kind,"Rockstar Lemonade")
        async with self.db.pool.acquire() as c:
            self.assertEqual(await c.fetchval("SELECT nickname FROM rc_businesses"),"Rockstar Lemonade")
            await c.execute("UPDATE rc_businesses SET collected_at=now()-interval '1 day'")
        await b.sell.callback(b,self.interaction(10),kind)
        self.assertEqual((await self.db.balance(1,10))["wallet"],9500)
        async with self.db.pool.acquire() as c:
            self.assertFalse(await c.fetchval("SELECT 1 FROM rc_businesses"))

    async def test_business_purchases_use_bank_and_wallet_atomically(self):
        from cogs.businesses import Businesses
        from discord import app_commands
        from utils.reconciliation import account_reconciliation
        b=Businesses(self.bot)
        technology=app_commands.Choice(name="technology",value="technology")
        coffee=app_commands.Choice(name="coffee",value="coffee")
        foodtruck=app_commands.Choice(name="foodtruck",value="foodtruck")
        async with self.db.pool.acquire() as c,c.transaction():
            await self.db.change(c,1,10,"bank-funded","owner:add",-1000,100003173)
            await self.db.change(c,1,20,"split-funded","owner:add",0,24000)
        purchase=self.interaction(10)
        await b.buy.callback(b,purchase,technology)
        self.assertEqual(await self.db.balance(1,10),{"wallet":0,"bank":75003173})
        self.assertIn("Bank: 25,000,000 RC",purchase.followup.send.call_args.kwargs["embed"].description)
        await b.buy.callback(b,self.interaction(10),technology)
        self.assertEqual(await self.db.balance(1,10),{"wallet":0,"bank":75003173})
        async with self.db.pool.acquire() as c:
            await c.execute("UPDATE rc_businesses SET collected_at=now()+interval '1 hour' WHERE user_id=10 AND kind='technology'")
        await b.upgrade.callback(b,self.interaction(10),technology)
        self.assertEqual(await self.db.balance(1,10),{"wallet":0,"bank":62503173})
        await b.buy.callback(b,self.interaction(20),coffee)
        self.assertEqual(await self.db.balance(1,20),{"wallet":0,"bank":0})
        failed=self.interaction(20)
        await b.buy.callback(b,failed,foodtruck)
        self.assertIn("Shortfall: 15,000 RC",failed.followup.send.call_args.kwargs["embed"].description)
        async with self.db.pool.acquire() as c,c.transaction():
            self.assertFalse(await c.fetchval("SELECT 1 FROM rc_businesses WHERE user_id=20 AND kind='foodtruck'"))
            self.assertEqual(await c.fetchval("SELECT level FROM rc_businesses WHERE user_id=10 AND kind='technology'"),2)
            row=await c.fetchrow("SELECT wallet_delta,bank_delta FROM rc_ledger WHERE user_id=20 AND kind='business:buy'")
            self.assertEqual(dict(row),{"wallet_delta":-1000,"bank_delta":-24000})
            await c.execute("INSERT INTO rc_account_controls(guild_id,user_id,frozen) VALUES(1,10,TRUE)")
            self.assertEqual(await account_reconciliation(c,1),[])
        frozen=self.interaction(10)
        await b.buy.callback(b,frozen,coffee)
        self.assertIn("frozen",frozen.followup.send.call_args.kwargs["embed"].description)
        self.assertEqual(await self.db.balance(1,10),{"wallet":0,"bank":62503173})
        async with self.db.pool.acquire() as c:
            self.assertFalse(await c.fetchval("SELECT 1 FROM rc_businesses WHERE user_id=10 AND kind='coffee'"))

    async def test_crime_reward_overflow_reserved_and_replay_rejected(self):
        from cogs.rewards_extra import RewardsExtra
        cog=RewardsExtra(self.bot)
        async with self.db.pool.acquire() as c,c.transaction():
            await self.db.change(c,1,10,"fund","owner:add",999999000)
        i=self.interaction(10)
        with patch("cogs.rewards_extra.secrets.randbelow",return_value=0):
            await cog.crime.callback(cog,i)
        self.assertEqual((await self.db.balance(1,10))["wallet"],1000000000)
        async with self.db.pool.acquire() as c:
            self.assertEqual(await c.fetchval("SELECT amount FROM rc_pending_payouts WHERE operation_id=$1",str(i.id)),1000)
            self.assertEqual(await c.fetchval("SELECT amount FROM rc_payout_totals WHERE operation_id=$1",str(i.id)),1000)
            # A replay after cooldown expires still cannot receive a second award.
            await c.execute("UPDATE rc_cooldowns SET available_at=now()-interval '1 second' WHERE reward='crime'")
        with patch("cogs.rewards_extra.secrets.randbelow",return_value=0):
            await cog.crime.callback(cog,i)
        async with self.db.pool.acquire() as c:
            self.assertEqual(await c.fetchval("SELECT sum(amount) FROM rc_pending_payouts"),1000)
        await self.db.move(1,10,"deposit",1000,True)
        self.assertEqual(await self.db.claim_payouts(1,10,"claim"),(1000,0))

    async def test_cosmetic_unlock_survives_failed_equip_and_restart(self):
        from cogs.cosmetics import Cosmetics
        from unittest.mock import MagicMock
        import discord
        class Top:
            def __gt__(self,other):
                return True
        role=MagicMock(id=99,managed=False,permissions=discord.Permissions.none())
        role.is_default.return_value=False
        guild=SimpleNamespace(id=1,owner_id=10,channels=[],
            me=SimpleNamespace(top_role=Top(),guild_permissions=discord.Permissions(manage_roles=True)),
            get_role=lambda _:role)
        def interaction(user):
            i=self.interaction(user)
            i.guild=guild
            i.user.add_roles=AsyncMock()
            i.user.remove_roles=AsyncMock()
            return i
        original=Cosmetics(self.bot)
        await original.configure.callback(original,interaction(10),role,200)
        await asyncio.gather(*(original.buy.callback(original,interaction(20),role,200) for _ in range(2)))
        self.assertEqual((await self.db.balance(1,20))["wallet"],800)
        failed=interaction(20)
        failed.user.add_roles.side_effect=discord.Forbidden(SimpleNamespace(status=403,reason="Forbidden"),"test")
        await original.equip.callback(original,failed,role)
        failed.user.add_roles.assert_awaited_once()
        new=Cosmetics(self.bot)
        equipped=interaction(20)
        await new.equip.callback(new,equipped,role)
        equipped.user.add_roles.assert_awaited_once_with(role,reason="Rockstar purchased cosmetic role")
        await new.unequip.callback(new,equipped,role)
        equipped.user.remove_roles.assert_awaited_once_with(role,reason="Rockstar cosmetic unequip")
        async with self.db.pool.acquire() as c:
            self.assertEqual(await c.fetchval("SELECT count(*) FROM rc_cosmetic_unlocks"),1)
        self.assertEqual((await self.db.balance(1,20))["wallet"],800)

