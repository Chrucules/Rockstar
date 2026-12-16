import discord
from discord import app_commands
from discord.ext import commands
from utils.database import EconomyError

class Poker(commands.Cog):
    poker=app_commands.Group(name="poker",description="Texas Hold'em tables",guild_only=True)
    def __init__(self,bot):
        self.bot=bot

    async def run(self,i,action):
        await i.response.defer(ephemeral=True)
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await i.followup.send("Economy unavailable.",ephemeral=True)
            return
        db=economy.db
        try:
            async with db.pool.acquire() as c,c.transaction():
                await c.execute("SELECT pg_advisory_xact_lock(748291039)")
                await c.execute("""CREATE TABLE IF NOT EXISTS rc_poker_tables (
                    id BIGINT PRIMARY KEY,guild_id BIGINT NOT NULL,host BIGINT NOT NULL,
                    buyin BIGINT NOT NULL CHECK(buyin>0),status TEXT NOT NULL DEFAULT 'waiting');
                    CREATE TABLE IF NOT EXISTS rc_poker_seats (
                    table_id BIGINT REFERENCES rc_poker_tables(id) ON DELETE CASCADE,
                    guild_id BIGINT NOT NULL,user_id BIGINT NOT NULL,
                    stack BIGINT NOT NULL CHECK(stack>=0),PRIMARY KEY(table_id,user_id),
                    UNIQUE(guild_id,user_id))""")
                body=await action(db,c,i.guild_id,i.user.id)
        except EconomyError as exc:
            body=str(exc)
        await i.followup.send(embed=discord.Embed(title="⭐ Poker",description=body,color=0xFFD700),ephemeral=True)

    async def seat(self,db,c,g,u,table,op):
        if await c.fetchval("SELECT 1 FROM rc_poker_seats WHERE guild_id=$1 AND user_id=$2",g,u):
            raise EconomyError("Leave your current table first.")
        if await c.fetchval("SELECT count(*) FROM rc_poker_seats WHERE table_id=$1",table["id"])>=6:
            raise EconomyError("Table full.")
        await db.change(c,g,u,op,"poker:buyin",-table["buyin"])
        await c.execute("INSERT INTO rc_poker_seats VALUES($1,$2,$3,$4)",table["id"],g,u,table["buyin"])

    @poker.command(name="create",description="Create a six-seat poker lobby")
    async def create(self,interaction:discord.Interaction,buyin:app_commands.Range[int,100,1000000]):
        async def action(db,c,g,u):
            table=await c.fetchrow("INSERT INTO rc_poker_tables(id,guild_id,host,buyin) VALUES($1,$2,$3,$4) RETURNING *",interaction.id,g,u,buyin)
            await self.seat(db,c,g,u,table,str(interaction.id)+":buyin")
            return f"Table {table['id']} created. Buy-in: {buyin:,} RC."
        await self.run(interaction,action)

    @poker.command(name="join",description="Join a waiting poker table")
    async def join(self,interaction:discord.Interaction,table_id:str):
        async def action(db,c,g,u):
            if not table_id.isascii() or not table_id.isdecimal() or len(table_id)>19 or not 0<int(table_id)<2**63:
                raise EconomyError("Invalid table ID.")
            table=await c.fetchrow("SELECT * FROM rc_poker_tables WHERE id=$1 AND guild_id=$2 AND status='waiting'",int(table_id),g)
            if not table:
                raise EconomyError("Waiting table not found.")
            await self.seat(db,c,g,u,table,str(interaction.id)+":buyin")
            return "Seat reserved."
        await self.run(interaction,action)

    @poker.command(name="leave",description="Leave a waiting table and recover your stack")
    async def leave(self,interaction:discord.Interaction):
        async def action(db,c,g,u):
            row=await c.fetchrow("SELECT s.*,t.status,t.host FROM rc_poker_seats s JOIN rc_poker_tables t ON t.id=s.table_id WHERE s.guild_id=$1 AND s.user_id=$2",g,u)
            if not row or row["status"]!="waiting":
                raise EconomyError("No waiting table to leave.")
            await db.payout(c,g,u,str(interaction.id)+":refund","poker:refund",row["stack"])
            await c.execute("DELETE FROM rc_poker_seats WHERE table_id=$1 AND user_id=$2",row["table_id"],u)
            successor=await c.fetchval("SELECT min(user_id) FROM rc_poker_seats WHERE table_id=$1",row["table_id"])
            if successor is None:
                await c.execute("DELETE FROM rc_poker_tables WHERE id=$1",row["table_id"])
            elif row["host"]==u:
                await c.execute("UPDATE rc_poker_tables SET host=$2 WHERE id=$1",row["table_id"],successor)
            return f"Returned {row['stack']:,} RC."
        await self.run(interaction,action)

    @poker.command(name="tables",description="List poker lobbies in this server")
    async def tables(self,interaction:discord.Interaction):
        async def action(db,c,g,u):
            rows=await c.fetch("SELECT t.id,t.buyin,count(s.user_id) AS seats FROM rc_poker_tables t JOIN rc_poker_seats s ON t.id=s.table_id WHERE t.guild_id=$1 AND t.status='waiting' GROUP BY t.id,t.buyin ORDER BY t.id LIMIT 15",g)
            return "\n".join(f"{r['id']} | {r['buyin']:,} RC | {r['seats']}/6" for r in rows) or "No waiting tables."
        await self.run(interaction,action)

async def setup(bot):
    await bot.add_cog(Poker(bot))
