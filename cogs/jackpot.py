import logging
import secrets
import discord
from utils.embeds import branded_embed
from discord import app_commands
from discord.ext import commands, tasks
from utils.database import EconomyError

class Jackpot(commands.Cog):
    jackpot=app_commands.Group(name="jackpot",description="Fictional RC jackpot",guild_only=True)

    def __init__(self,bot):
        self.bot=bot

    async def schema(self,c):
        await c.execute("SELECT pg_advisory_xact_lock(748291040)")
        await c.execute("""CREATE TABLE IF NOT EXISTS rc_jackpot_rounds (
            id BIGINT PRIMARY KEY,guild_id BIGINT NOT NULL,expires TIMESTAMPTZ NOT NULL,
            settled BOOLEAN NOT NULL DEFAULT FALSE,winner BIGINT,pot BIGINT NOT NULL DEFAULT 0);
            CREATE UNIQUE INDEX IF NOT EXISTS rc_jackpot_active ON rc_jackpot_rounds(guild_id) WHERE NOT settled;
            CREATE TABLE IF NOT EXISTS rc_jackpot_entries (
            round_id BIGINT REFERENCES rc_jackpot_rounds(id),user_id BIGINT NOT NULL,
            amount BIGINT NOT NULL CHECK(amount BETWEEN 1 AND 1000000),
            PRIMARY KEY(round_id,user_id))""")

    async def settle(self,db,c,row):
        entries=await c.fetch("SELECT * FROM rc_jackpot_entries WHERE round_id=$1 ORDER BY user_id",row["id"])
        total=sum(e["amount"] for e in entries)
        winner=None
        if len(entries)<2:
            for e in entries:
                await db.payout(c,row["guild_id"],e["user_id"],f"jackpot:{row['id']}:{e['user_id']}:refund","jackpot:refund",e["amount"])
        else:
            draw=secrets.randbelow(total)
            for e in entries:
                if draw<e["amount"]:
                    winner=e["user_id"]
                    break
                draw-=e["amount"]
            await db.payout(c,row["guild_id"],winner,f"jackpot:{row['id']}:winner","jackpot:result",total)
        await c.execute("UPDATE rc_jackpot_rounds SET settled=TRUE,winner=$2,pot=$3 WHERE id=$1",row["id"],winner,total)

    async def run(self,i,action):
        await i.response.defer(ephemeral=False)
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await i.followup.send("Economy unavailable.",ephemeral=False,allowed_mentions=discord.AllowedMentions.none())
            return
        db=economy.db
        try:
            async with db.pool.acquire() as c,c.transaction():
                await self.schema(c)
                row=await c.fetchrow("SELECT * FROM rc_jackpot_rounds WHERE guild_id=$1 AND NOT settled FOR UPDATE",i.guild_id)
                if row and await c.fetchval("SELECT expires<=clock_timestamp() FROM rc_jackpot_rounds WHERE id=$1",row["id"]):
                    await self.settle(db,c,row)
                    row=None
                try:
                    async with c.transaction():
                        body=await action(db,c,row)
                except EconomyError as exc:
                    body=str(exc)
        except EconomyError as exc:
            body=str(exc)
        await i.followup.send(embed=branded_embed(section="Casino", title="⭐ Jackpot",description=body,color=0xFFD700),ephemeral=False,allowed_mentions=discord.AllowedMentions.none())

    @jackpot.command(name="join",description="Enter the three-minute jackpot round")
    async def join(self,interaction:discord.Interaction,wager:app_commands.Range[int,1,1000000]):
        async def action(db,c,row):
            g,u=interaction.guild_id,interaction.user.id
            if row is None:
                row=await c.fetchrow("INSERT INTO rc_jackpot_rounds(id,guild_id,expires) VALUES($1,$2,now()+interval '3 minutes') RETURNING *",interaction.id,g)
            old=await c.fetchval("SELECT amount FROM rc_jackpot_entries WHERE round_id=$1 AND user_id=$2",row["id"],u) or 0
            if old+wager>1000000:
                raise EconomyError("Maximum total entry is 1,000,000 RC.")
            await db.stake(c,g,u,str(interaction.id)+":stake","jackpot:stake",wager)
            await c.execute("INSERT INTO rc_jackpot_entries VALUES($1,$2,$3) ON CONFLICT(round_id,user_id) DO UPDATE SET amount=rc_jackpot_entries.amount+EXCLUDED.amount",row["id"],u,wager)
            total=await c.fetchval("SELECT sum(amount) FROM rc_jackpot_entries WHERE round_id=$1",row["id"])
            return f"Entry: {old+wager:,} RC | Pot: {total:,} RC | Current chance: {(old+wager)/total:.2%}. Closes <t:{int(row['expires'].timestamp())}:R>."
        await self.run(interaction,action)

    @jackpot.command(name="status",description="View the current jackpot and your odds")
    async def status(self,interaction:discord.Interaction):
        async def action(db,c,row):
            if row is None:
                return "No active round. Use /jackpot join."
            entries=await c.fetch("SELECT user_id,amount FROM rc_jackpot_entries WHERE round_id=$1",row["id"])
            total=sum(e["amount"] for e in entries)
            own=sum(e["amount"] for e in entries if e["user_id"]==interaction.user.id)
            return f"Pot: {total:,} RC | Players: {len(entries)} | Your chance: {own/total:.2%}. Closes <t:{int(row['expires'].timestamp())}:R>."
        await self.run(interaction,action)

    @jackpot.command(name="history",description="View recent jackpot results")
    async def history(self,interaction:discord.Interaction):
        async def action(db,c,row):
            rows=await c.fetch("SELECT winner,pot FROM rc_jackpot_rounds WHERE guild_id=$1 AND settled ORDER BY id DESC LIMIT 10",interaction.guild_id)
            return "\n".join(f"<@{r['winner']}> won {r['pot']:,} RC" if r["winner"] else f"Refunded {r['pot']:,} RC" for r in rows) or "No completed rounds."
        await self.run(interaction,action)

    @jackpot.command(name="rules",description="View jackpot odds and rules")
    async def rules(self,interaction:discord.Interaction):
        await interaction.response.send_message("Three-minute rounds. Your chance equals your entry divided by the total pot. Winner receives the entire pot; fewer than two distinct players means refunds. Maximum entry 1,000,000 RC per player per round. Fictional credits only.",ephemeral=False,allowed_mentions=discord.AllowedMentions.none())

    async def cog_load(self):
        self.expire.start()

    async def cog_unload(self):
        self.expire.cancel()

    @tasks.loop(seconds=10)
    async def expire(self):
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            return
        db=economy.db
        try:
            async with db.pool.acquire() as c,c.transaction():
                await self.schema(c)
                rows=await c.fetch("SELECT * FROM rc_jackpot_rounds WHERE NOT settled AND expires<=now() ORDER BY id LIMIT 20 FOR UPDATE")
                for row in rows:
                    await self.settle(db,c,row)
        except Exception:
            logging.getLogger(__name__).exception("Jackpot settlement failed")

    @expire.before_loop
    async def ready(self):
        await self.bot.wait_until_ready()

async def setup(bot):
    await bot.add_cog(Jackpot(bot))

