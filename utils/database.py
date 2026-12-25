"""Transactional, guild-scoped fictional credit accounts."""
import os
import math
import asyncpg
from utils.progression import SCHEMA as PROGRESSION_SCHEMA, record_ledger_badges
from utils.admin_controls import SCHEMA as CONTROL_SCHEMA, restricted_activity

SCHEMA = """
CREATE TABLE IF NOT EXISTS rc_accounts (
 guild_id BIGINT NOT NULL, user_id BIGINT NOT NULL,
 wallet BIGINT NOT NULL DEFAULT 1000 CHECK(wallet BETWEEN 0 AND 1000000000),
 bank BIGINT NOT NULL DEFAULT 0 CHECK(bank BETWEEN 0 AND 10000000000),
 PRIMARY KEY(guild_id,user_id)
);
CREATE TABLE IF NOT EXISTS rc_ledger (
 operation_id TEXT PRIMARY KEY, guild_id BIGINT NOT NULL,
 user_id BIGINT NOT NULL, kind TEXT NOT NULL,
 wallet_delta BIGINT NOT NULL, bank_delta BIGINT NOT NULL,
 created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS rc_pending_payouts (
 operation_id TEXT PRIMARY KEY, guild_id BIGINT NOT NULL, user_id BIGINT NOT NULL,
 amount BIGINT NOT NULL CHECK(amount >= 0), kind TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rc_payout_totals (
 operation_id TEXT PRIMARY KEY REFERENCES rc_ledger(operation_id), amount BIGINT NOT NULL CHECK(amount>=0)
);
CREATE TABLE IF NOT EXISTS rc_casino_settings (
 guild_id BIGINT PRIMARY KEY, enabled BOOLEAN NOT NULL DEFAULT TRUE
);
CREATE TABLE IF NOT EXISTS rc_casino_limits (
 guild_id BIGINT NOT NULL,user_id BIGINT NOT NULL,
 daily_limit BIGINT NOT NULL DEFAULT 10000000 CHECK(daily_limit BETWEEN 0 AND 10000000),
 excluded_until TIMESTAMPTZ, PRIMARY KEY(guild_id,user_id)
);
CREATE TABLE IF NOT EXISTS rc_cooldowns (
 guild_id BIGINT NOT NULL, user_id BIGINT NOT NULL, reward TEXT NOT NULL,
 available_at TIMESTAMPTZ NOT NULL,
 PRIMARY KEY(guild_id,user_id,reward)
);
CREATE INDEX IF NOT EXISTS rc_ledger_recent_idx
 ON rc_ledger(guild_id,user_id,created_at DESC,operation_id DESC);
CREATE INDEX IF NOT EXISTS rc_pending_active_idx
 ON rc_pending_payouts(guild_id,user_id,operation_id) WHERE amount>0;
""" + PROGRESSION_SCHEMA + CONTROL_SCHEMA

CASINO_STAKES = frozenset({
    "coinflip:stake", "dice:stake", "slots:stake", "rps:stake",
    "blackjack:stake", "mines:stake", "poker:buyin", "jackpot:stake",
})

class EconomyError(Exception):
    pass

class Database:
    def __init__(self):
        self.pool = None

    async def open(self):
        url = os.environ.get("DATABASE_URL")
        if not url:
            raise RuntimeError("DATABASE_URL is required")
        self.pool = await asyncpg.create_pool(url, min_size=1, max_size=5, command_timeout=15)
        try:
            async with self.pool.acquire() as conn:
                async with conn.transaction():
                    await conn.execute("SELECT pg_advisory_xact_lock(748291031)")
                    await conn.execute(SCHEMA)
                    await self.backfill_openings(conn)
        except BaseException:
            await self.close()
            raise

    async def close(self):
        if self.pool is not None:
            await self.pool.close()
            self.pool = None

    async def backfill_openings(self,conn):
        """Record a legacy starter grant only when ledger arithmetic proves it.
        Never alter balances or infer a missing/unexplained balance adjustment.
        Opening backfill time is the migration time, not the original join date.
        """
        await conn.execute("""WITH totals AS (
            SELECT guild_id,user_id,sum(wallet_delta) AS wallet,sum(bank_delta) AS bank
            FROM rc_ledger GROUP BY guild_id,user_id
        )
        INSERT INTO rc_ledger(operation_id,guild_id,user_id,kind,wallet_delta,bank_delta)
        SELECT 'account:open:'||a.guild_id::text||':'||a.user_id::text,
               a.guild_id,a.user_id,'account:opening_backfill',1000,0
        FROM rc_accounts a LEFT JOIN totals t USING(guild_id,user_id)
        WHERE a.wallet-coalesce(t.wallet,0)=1000 AND a.bank-coalesce(t.bank,0)=0
          AND NOT EXISTS(SELECT 1 FROM rc_ledger l WHERE l.operation_id=
            'account:open:'||a.guild_id::text||':'||a.user_id::text)
        ON CONFLICT DO NOTHING""")

    async def account(self, conn, guild, user):
        if not conn.is_in_transaction():
            raise EconomyError("Account changes require an active transaction.")
        row=await conn.fetchrow(
            "SELECT wallet,bank FROM rc_accounts WHERE guild_id=$1 AND user_id=$2 FOR UPDATE",
            guild,user)
        if row is not None:
            return row
        created=await conn.fetchrow(
            "INSERT INTO rc_accounts(guild_id,user_id) VALUES($1,$2) ON CONFLICT DO NOTHING RETURNING wallet,bank",
            guild,user)
        if created is not None:
            await conn.execute("""INSERT INTO rc_ledger(operation_id,guild_id,user_id,kind,wallet_delta,bank_delta)
                VALUES($1,$2,$3,'account:open',$4,$5)""",
                f"account:open:{guild}:{user}",guild,user,created["wallet"],created["bank"])
            return created
        return await conn.fetchrow(
            "SELECT wallet,bank FROM rc_accounts WHERE guild_id=$1 AND user_id=$2 FOR UPDATE",
            guild,user)

    async def balance(self,guild,user):
        async with self.pool.acquire() as conn, conn.transaction():
            return dict(await self.account(conn,guild,user))

    async def stake(self, conn, guild, user, operation, kind, amount):
        """Debit a fictional-credit wager, wallet first then bank, atomically."""
        if kind not in CASINO_STAKES or type(amount) is not int or not 1 <= amount <= 1000000:
            raise EconomyError("Invalid casino wager.")
        row = await self.account(conn, guild, user)
        wallet, bank = row["wallet"], row["bank"]
        if wallet + bank < amount:
            raise EconomyError(
                f"Insufficient funds for <@{user}>. Wager: {amount:,} RC | "
                f"Wallet: {wallet:,} RC | Bank: {bank:,} RC | "
                f"Shortfall: {amount-wallet-bank:,} RC."
            )
        wallet_used = min(wallet, amount)
        return await self.change(conn, guild, user, operation, kind,
                                 -wallet_used, -(amount-wallet_used))

    async def change(self,conn,guild,user,operation,kind,wallet_delta,bank_delta=0):
        if type(wallet_delta) is not int or type(bank_delta) is not int or not operation or not kind:
            raise EconomyError("Invalid ledger operation.")
        row = await self.account(conn,guild,user)
        outgoing,maintenance=restricted_activity(kind,wallet_delta,bank_delta)
        if outgoing and await conn.fetchval("SELECT frozen FROM rc_account_controls WHERE guild_id=$1 AND user_id=$2",guild,user):
            raise EconomyError("Outgoing economy transactions are frozen for this account.")
        # A maintenance toggle takes effect for subsequent actions. Commands
        # already in flight and existing game settlements may complete.
        if maintenance and await conn.fetchval("SELECT maintenance FROM rc_economy_controls WHERE guild_id=$1",guild):
            raise EconomyError("The economy is in maintenance mode. New spending and reward claims are paused.")
        if kind in CASINO_STAKES and (wallet_delta < 0 or bank_delta < 0):
            # Missing settings means enabled. Avoid taking a shared write-row
            # lock while holding multiple player accounts, which can deadlock
            # with the first wager or a concurrent administrator toggle.
            enabled=await conn.fetchval("SELECT enabled FROM rc_casino_settings WHERE guild_id=$1",guild)
            if enabled is False:
                raise EconomyError("Casino is disabled in this server.")
            await conn.execute("INSERT INTO rc_casino_limits(guild_id,user_id) VALUES($1,$2) ON CONFLICT DO NOTHING",guild,user)
            limits=await conn.fetchrow("SELECT daily_limit,coalesce(excluded_until>now(),FALSE) AS excluded FROM rc_casino_limits WHERE guild_id=$1 AND user_id=$2 FOR UPDATE",guild,user)
            if limits["excluded"]:
                raise EconomyError("Your casino self-exclusion is active.")
            used=await conn.fetchval("""SELECT coalesce(sum(-wallet_delta-bank_delta),0) FROM rc_ledger
                WHERE guild_id=$1 AND user_id=$2 AND created_at>=date_trunc('day',now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'
                AND (wallet_delta<0 OR bank_delta<0) AND kind IN ('coinflip:stake','dice:stake','slots:stake','rps:stake','blackjack:stake','mines:stake','poker:buyin','jackpot:stake')""",guild,user)
            wager = -wallet_delta-bank_delta
            if used+wager>limits["daily_limit"]:
                remaining = max(0, limits["daily_limit"]-used)
                raise EconomyError(f"Daily casino wager limit reached for <@{user}>. "
                                   f"Remaining today: {remaining:,} RC | Wager: {wager:,} RC. Resets at midnight UTC.")
        wallet = row["wallet"] + wallet_delta
        bank = row["bank"] + bank_delta
        if not 0 <= wallet <= 1000000000 or not 0 <= bank <= 10000000000:
            raise EconomyError("Insufficient funds or balance limit exceeded.")
        inserted = await conn.fetchval(
            """INSERT INTO rc_ledger(operation_id,guild_id,user_id,kind,wallet_delta,bank_delta)
               VALUES($1,$2,$3,$4,$5,$6) ON CONFLICT DO NOTHING RETURNING operation_id""",
            operation,guild,user,kind,wallet_delta,bank_delta)
        if inserted is None:
            raise EconomyError("Transaction already processed.")
        await conn.execute("UPDATE rc_accounts SET wallet=$3,bank=$4 WHERE guild_id=$1 AND user_id=$2",
                           guild,user,wallet,bank)
        await record_ledger_badges(conn,guild,user,kind,wallet+bank)
        return wallet,bank

    async def payout(self,conn,guild,user,operation,kind,amount):
        if type(amount) is not int or not 0 <= amount <= 2**63-1:
            raise EconomyError("Invalid payout.")
        row=await self.account(conn,guild,user)
        immediate=min(amount,1000000000-row["wallet"])
        await self.change(conn,guild,user,operation,kind,immediate)
        await conn.execute("INSERT INTO rc_payout_totals VALUES($1,$2)",operation,amount)
        overflow=amount-immediate
        if overflow:
            await conn.execute("INSERT INTO rc_pending_payouts(operation_id,guild_id,user_id,amount,kind) VALUES($1,$2,$3,$4,$5)",operation,guild,user,overflow,kind)
        return overflow

    async def claim_payouts(self,guild,user,operation):
        async with self.pool.acquire() as conn, conn.transaction():
            row=await self.account(conn,guild,user)
            space=1000000000-row["wallet"]
            rows=await conn.fetch("SELECT operation_id,amount FROM rc_pending_payouts WHERE guild_id=$1 AND user_id=$2 AND amount>0 ORDER BY operation_id FOR UPDATE",guild,user)
            claimed=0
            for pending in rows:
                take=min(space,pending["amount"])
                if not take:
                    break
                await conn.execute("UPDATE rc_pending_payouts SET amount=amount-$2 WHERE operation_id=$1",pending["operation_id"],take)
                claimed+=take
                space-=take
            if claimed:
                await self.change(conn,guild,user,operation,"payout:claim",claimed)
            return claimed,sum(p["amount"] for p in rows)-claimed

    async def move(self,guild,user,operation,amount,deposit):
        if type(amount) is not int or amount <= 0 or amount > 10000000000:
            raise EconomyError("Invalid amount.")
        async with self.pool.acquire() as conn, conn.transaction():
            return await self.change(conn,guild,user,operation,"deposit" if deposit else "withdraw",
                                     -amount if deposit else amount,amount if deposit else -amount)

    async def pay(self,guild,sender,recipient,operation,amount):
        """Transfer fictional credits, taking wallet funds before bank funds.

        Both accounts are locked in ascending user order. The debit, credit,
        pending overflow and ledger entries commit together or roll back.
        """
        if sender == recipient:
            raise EconomyError("You cannot pay yourself.")
        if type(amount) is not int or not 0 < amount <= 1000000000:
            raise EconomyError("Transfer amount must be between 1 and 1,000,000,000 RC.")
        async with self.pool.acquire() as conn, conn.transaction():
            rows = {}
            for user in sorted((sender,recipient)):
                rows[user] = await self.account(conn,guild,user)
            wallet, bank = rows[sender]["wallet"], rows[sender]["bank"]
            if wallet + bank < amount:
                raise EconomyError(
                    f"Insufficient funds. Payment: {amount:,} RC | "
                    f"Wallet: {wallet:,} RC | Bank: {bank:,} RC | "
                    f"Shortfall: {amount-wallet-bank:,} RC."
                )
            wallet_used = min(wallet, amount)
            await self.change(conn,guild,sender,operation+":out","pay",
                              -wallet_used,-(amount-wallet_used))
            return await self.payout(conn,guild,recipient,operation+":in","receive",amount)

    async def reward(self,guild,user,operation,kind,amount,seconds):
        if type(amount) is not int or amount<=0 or not isinstance(seconds,(int,float)) or not math.isfinite(seconds) or seconds<=0:
            raise EconomyError("Invalid reward.")
        async with self.pool.acquire() as conn, conn.transaction():
            await self.account(conn,guild,user)
            ready = await conn.fetchval(
                """INSERT INTO rc_cooldowns(guild_id,user_id,reward,available_at)
                   VALUES($1,$2,$3,now()+$4*interval '1 second')
                   ON CONFLICT(guild_id,user_id,reward) DO UPDATE SET available_at=EXCLUDED.available_at
                   WHERE rc_cooldowns.available_at <= now() RETURNING available_at""",
                guild,user,kind,float(seconds))
            if ready is None:
                raise EconomyError("Reward is on cooldown.")
            await self.payout(conn,guild,user,operation,kind,amount)
            row=await self.account(conn,guild,user)
            return row["wallet"],row["bank"]

