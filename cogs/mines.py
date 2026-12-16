import math
import secrets
import discord
from discord import app_commands
from discord.ext import commands
from utils.database import EconomyError

class Mines(commands.Cog):
    mines=app_commands.Group(name="mines",description="Play fictional credit mines",guild_only=True)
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
                await c.execute("SELECT pg_advisory_xact_lock(748291035)")
                await c.execute("""CREATE TABLE IF NOT EXISTS rc_mines (
                    guild_id BIGINT NOT NULL,user_id BIGINT NOT NULL,game_id TEXT NOT NULL,
                    wager BIGINT NOT NULL,bombs INTEGER[] NOT NULL,revealed INTEGER[] NOT NULL,
                    PRIMARY KEY(guild_id,user_id))""")
                g,u=i.guild_id,i.user.id
                await db.account(c,g,u)
                row=await c.fetchrow("SELECT * FROM rc_mines WHERE guild_id=$1 AND user_id=$2 FOR UPDATE",g,u)
                body=await action(db,c,g,u,row)
        except EconomyError as exc:
            body=str(exc)
        await i.followup.send(embed=discord.Embed(title="⭐ Mines",description=body,color=0xFFD700),ephemeral=True)

    def payout(self,row,revealed):
        n=len(revealed)
        return min(100000000,row["wager"]*97*math.comb(25,n)//(100*math.comb(25-len(row["bombs"]),n))) if n else row["wager"]

    def board(self,revealed):
        return "\n".join(" ".join("💎" if x in revealed else f"`{x:02}`" for x in range(y,y+5)) for y in range(1,26,5))

    @mines.command(name="start",description="Start a persistent 25-tile mines game")
    async def start(self,interaction:discord.Interaction,wager:app_commands.Range[int,1,1000000],mines:app_commands.Range[int,1,24]):
        async def action(db,c,g,u,row):
            if row:
                raise EconomyError("Finish your existing game first.")
            game=str(interaction.id)
            bombs=secrets.SystemRandom().sample(range(1,26),mines)
            await db.change(c,g,u,game+":stake","mines:stake",-wager)
            await c.execute("INSERT INTO rc_mines VALUES($1,$2,$3,$4,$5,$6)",g,u,game,wager,bombs,[])
            return self.board([])+f"\n{mines} mines. Use /mines reveal or /mines cashout."
        await self.run(interaction,action)

    @mines.command(name="reveal",description="Reveal one numbered tile")
    async def reveal(self,interaction:discord.Interaction,tile:app_commands.Range[int,1,25]):
        async def action(db,c,g,u,row):
            if not row:
                raise EconomyError("No active game.")
            if tile in row["revealed"]:
                raise EconomyError("Already revealed.")
            if tile in row["bombs"]:
                await db.change(c,g,u,row["game_id"]+":result","mines:result",0)
                await c.execute("DELETE FROM rc_mines WHERE guild_id=$1 AND user_id=$2",g,u)
                return "💥 Mine hit. Wager lost."
            revealed=row["revealed"]+[tile]
            payout=self.payout(row,revealed)
            if len(revealed)==25-len(row["bombs"]):
                await db.change(c,g,u,row["game_id"]+":result","mines:result",payout)
                await c.execute("DELETE FROM rc_mines WHERE guild_id=$1 AND user_id=$2",g,u)
                return f"All safe tiles found! Return: {payout:,} RC."
            await c.execute("UPDATE rc_mines SET revealed=$3 WHERE guild_id=$1 AND user_id=$2",g,u,revealed)
            return self.board(revealed)+f"\nCashout: {payout:,} RC."
        await self.run(interaction,action)

    @mines.command(name="cashout",description="Collect the current mines return")
    async def cashout(self,interaction:discord.Interaction):
        async def action(db,c,g,u,row):
            if not row:
                raise EconomyError("No active game.")
            payout=self.payout(row,row["revealed"])
            await db.change(c,g,u,row["game_id"]+":result","mines:result",payout)
            await c.execute("DELETE FROM rc_mines WHERE guild_id=$1 AND user_id=$2",g,u)
            return f"Cashed out {payout:,} RC."
        await self.run(interaction,action)

    @mines.command(name="board",description="Resume viewing your active board")
    async def status(self,interaction:discord.Interaction):
        async def action(db,c,g,u,row):
            if not row:
                raise EconomyError("No active game.")
            return self.board(row["revealed"])+f"\nCashout: {self.payout(row,row['revealed']):,} RC."
        await self.run(interaction,action)

async def setup(bot):
    await bot.add_cog(Mines(bot))
