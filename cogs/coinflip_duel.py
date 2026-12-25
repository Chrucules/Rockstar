import secrets
import discord
from utils.embeds import branded_embed, duel_error_message
from discord import app_commands
from discord.ext import commands
from utils.database import EconomyError

class CoinflipDuel(commands.Cog):
    coinflipduel=app_commands.Group(name="coinflipduel",description="Challenge another player to a fictional RC coinflip",guild_only=True)
    def __init__(self,bot):
        self.bot=bot

    async def run(self,i,action):
        await i.response.defer(ephemeral=False)
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await i.followup.send("Economy unavailable.",ephemeral=False,allowed_mentions=discord.AllowedMentions.none())
            return
        db=economy.db
        try:
            async with db.pool.acquire() as c,c.transaction():
                await c.execute("SELECT pg_advisory_xact_lock(748291041)")
                await c.execute("""CREATE TABLE IF NOT EXISTS rc_coinflip_duels(
                    id BIGINT PRIMARY KEY,guild_id BIGINT NOT NULL,challenger BIGINT NOT NULL,
                    opponent BIGINT NOT NULL,wager BIGINT NOT NULL CHECK(wager BETWEEN 1 AND 1000000),
                    expires TIMESTAMPTZ NOT NULL DEFAULT now()+interval '5 minutes',
                    status TEXT NOT NULL DEFAULT 'pending',winner BIGINT,
                    CHECK(challenger<>opponent))""")
                await c.execute("UPDATE rc_coinflip_duels SET status='expired' WHERE status='pending' AND expires<=clock_timestamp()")
                try:
                    async with c.transaction():
                        body=await action(db,c,i.guild_id,i.user.id)
                except EconomyError as exc:
                    body=duel_error_message(exc)
        except EconomyError as exc:
            body=duel_error_message(exc)
        await i.followup.send(embed=branded_embed(section="Casino", title="⭐ Coinflip Duel",description=body,color=0xFFD700),ephemeral=False,allowed_mentions=discord.AllowedMentions.none())

    @coinflipduel.command(name="challenge",description="Offer an equal-wager coinflip to another player")
    async def challenge(self,interaction:discord.Interaction,opponent:discord.Member,wager:app_commands.Range[int,1,1000000]):
        async def action(db,c,g,u):
            if opponent.bot or opponent.id==u:
                raise EconomyError("Choose another human player.")
            if await c.fetchval("SELECT count(*) FROM rc_coinflip_duels WHERE guild_id=$1 AND challenger=$2 AND status='pending'",g,u)>=5:
                raise EconomyError("You already have five pending challenges.")
            await c.execute("INSERT INTO rc_coinflip_duels(id,guild_id,challenger,opponent,wager) VALUES($1,$2,$3,$4,$5)",interaction.id,g,u,opponent.id,wager)
            return f"Challenge ID: {interaction.id}\nOpponent: {opponent.mention}\nEach wagers {wager:,} RC. Share the ID with your opponent. They have five minutes to accept. No credits are reserved before acceptance."
        await self.run(interaction,action)

    @coinflipduel.command(name="accept",description="Accept a challenge and immediately settle the coinflip")
    async def accept(self,interaction:discord.Interaction,challenge_id:str):
        async def action(db,c,g,u):
            row=await self.lookup(c,g,challenge_id)
            if row["opponent"]!=u or row["status"]!="pending":
                raise EconomyError("This challenge is not available to you.")
            players=sorted((row["challenger"],row["opponent"]))
            for player in players:
                await db.account(c,g,player)
            for player in players:
                await db.stake(c,g,player,f"coinflip:{row['id']}:{player}:stake","coinflip:stake",row["wager"])
            winner=secrets.choice(players)
            for player in players:
                await db.payout(c,g,player,f"coinflip:{row['id']}:{player}:result","coinflip:result",row["wager"]*2 if player==winner else 0)
            await c.execute("UPDATE rc_coinflip_duels SET status='settled',winner=$2 WHERE id=$1",row["id"],winner)
            return f"<@{winner}> wins {row['wager']*2:,} RC! Both players had a 50% chance."
        await self.run(interaction,action)

    async def lookup(self,c,g,challenge_id):
        if not challenge_id.isascii() or not challenge_id.isdecimal() or len(challenge_id)>19 or not 0<int(challenge_id)<=9223372036854775807:
            raise EconomyError("Invalid challenge ID.")
        row=await c.fetchrow("SELECT * FROM rc_coinflip_duels WHERE id=$1 AND guild_id=$2 FOR UPDATE",int(challenge_id),g)
        if row is None:
            raise EconomyError("Challenge not found.")
        return row

    @coinflipduel.command(name="cancel",description="Withdraw or decline a pending challenge")
    async def cancel(self,interaction:discord.Interaction,challenge_id:str):
        async def action(db,c,g,u):
            row=await self.lookup(c,g,challenge_id)
            if u not in (row["challenger"],row["opponent"]) or row["status"]!="pending":
                raise EconomyError("You cannot cancel this challenge.")
            await c.execute("UPDATE rc_coinflip_duels SET status='canceled' WHERE id=$1",row["id"])
            return "Challenge canceled. No credits were deducted."
        await self.run(interaction,action)

    @coinflipduel.command(name="result",description="Check the status or result of your challenge")
    async def result(self,interaction:discord.Interaction,challenge_id:str):
        async def action(db,c,g,u):
            row=await self.lookup(c,g,challenge_id)
            if u not in (row["challenger"],row["opponent"]):
                raise EconomyError("This is not your challenge.")
            return f"Status: {row['status']}\nWager per player: {row['wager']:,} RC"+(f"\nWinner: <@{row['winner']}>" if row["winner"] else "")
        await self.run(interaction,action)

async def setup(bot):
    await bot.add_cog(CoinflipDuel(bot))

