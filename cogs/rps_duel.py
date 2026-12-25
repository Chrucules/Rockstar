import discord
from utils.embeds import branded_embed, duel_error_message
from discord import app_commands
from discord.ext import commands, tasks
import logging
from utils.database import EconomyError

class RPSDuel(commands.Cog):
    duel=app_commands.Group(name="rpsduel",description="Challenge another player to RPS",guild_only=True)
    def __init__(self,bot):
        self.bot=bot

    async def cog_load(self):
        self.expire_matches.start()

    async def cog_unload(self):
        self.expire_matches.cancel()

    @tasks.loop(seconds=30)
    async def expire_matches(self):
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            return
        try:
            async with economy.db.pool.acquire() as c,c.transaction():
                await self.cleanup(c,economy)
        except Exception:
            logging.getLogger(__name__).exception("RPS expiration cleanup failed")

    @expire_matches.before_loop
    async def before_expire(self):
        await self.bot.wait_until_ready()

    async def cleanup(self,c,economy):
        await c.execute("SELECT pg_advisory_xact_lock(748291037)")
        await c.execute("""CREATE TABLE IF NOT EXISTS rc_rps_duels (
            id BIGINT PRIMARY KEY,guild_id BIGINT NOT NULL,
            challenger BIGINT NOT NULL,opponent BIGINT NOT NULL,
            accepted BOOLEAN NOT NULL DEFAULT false,
            first_move TEXT,second_move TEXT,
            expires TIMESTAMPTZ NOT NULL DEFAULT now()+interval '5 minutes')""")
        await c.execute("ALTER TABLE rc_rps_duels ADD COLUMN IF NOT EXISTS wager BIGINT NOT NULL DEFAULT 0")
        await c.execute("ALTER TABLE rc_rps_duels ADD COLUMN IF NOT EXISTS settled BOOLEAN NOT NULL DEFAULT false")
        expired=await c.fetch("SELECT * FROM rc_rps_duels WHERE expires<=clock_timestamp() AND NOT settled FOR UPDATE")
        for row in expired:
            if row["accepted"] and row["wager"]:
                for uid in sorted((row["challenger"],row["opponent"])):
                    await economy.db.payout(c,row["guild_id"],uid,f"rps:{row['id']}:refund:{uid}","rps:refund",row["wager"])
            await c.execute("DELETE FROM rc_rps_duels WHERE id=$1",row["id"])
        await c.execute("DELETE FROM rc_rps_duels WHERE expires<=now() AND settled")

    async def run(self,i,action, *, private=False):
        await i.response.defer(ephemeral=private)
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await i.followup.send("Economy unavailable.",ephemeral=private,allowed_mentions=discord.AllowedMentions.none())
            return
        try:
            async with economy.db.pool.acquire() as c,c.transaction():
                await self.cleanup(c,economy)
                # The savepoint rolls back invalid user actions but commits
                # any already-due refunds processed by cleanup.
                try:
                    async with c.transaction():
                        body=await action(c)
                except EconomyError as exc:
                    body=duel_error_message(exc)
        except EconomyError as exc:
            body=duel_error_message(exc)
        await i.followup.send(embed=branded_embed(section="Casino", title="⭐ RPS Duel", description=body),ephemeral=private,allowed_mentions=discord.AllowedMentions.none())

    async def find(self,c,i,match):
        row=await c.fetchrow("SELECT * FROM rc_rps_duels WHERE id=$1 AND guild_id=$2 FOR UPDATE",match,i.guild_id)
        if not row or i.user.id not in (row["challenger"],row["opponent"]):
            raise EconomyError("Challenge unavailable.")
        return row

    @duel.command(name="challenge",description="Create a match with an optional RC wager")
    async def challenge(self,interaction:discord.Interaction,member:discord.Member,wager:app_commands.Range[int,0,1000000]=0):
        async def action(c):
            if member.bot or member.id==interaction.user.id:
                raise EconomyError("Choose another human player.")
            await c.execute("INSERT INTO rc_rps_duels(id,guild_id,challenger,opponent,wager) VALUES($1,$2,$3,$4,$5)",interaction.id,interaction.guild_id,interaction.user.id,member.id,wager)
            return f"Challenge created for {wager:,} RC per player. Send {member.display_name} this match ID: {interaction.id}. Expires in five minutes."
        await self.run(interaction,action)

    @duel.command(name="accept",description="Accept a challenge")
    async def accept(self,interaction:discord.Interaction,match_id:str):
        async def action(c):
            row=await self.find(c,interaction,parse_id(match_id))
            if interaction.user.id!=row["opponent"]:
                raise EconomyError("Only the challenged player can accept.")
            if row["accepted"]:
                raise EconomyError("Already accepted.")
            db=self.bot.get_cog("Economy").db
            if row["wager"]:
                players=sorted((row["challenger"],row["opponent"]))
                for uid in players:
                    await db.account(c,row["guild_id"],uid)
                for uid in players:
                    await db.stake(c,row["guild_id"],uid,f"rps:{row['id']}:stake:{uid}","rps:stake",row["wager"])
            await c.execute("UPDATE rc_rps_duels SET accepted=true WHERE id=$1",row["id"])
            return "Accepted. Both players can submit a private move."
        await self.run(interaction,action)

    @duel.command(name="decline",description="Cancel a challenge before moves are submitted")
    async def decline(self,interaction:discord.Interaction,match_id:str):
        async def action(c):
            row=await self.find(c,interaction,parse_id(match_id))
            if row["first_move"] or row["second_move"]:
                raise EconomyError("Moves already submitted.")
            if row["accepted"] and row["wager"]:
                db=self.bot.get_cog("Economy").db
                for uid in sorted((row["challenger"],row["opponent"])):
                    await db.payout(c,row["guild_id"],uid,f"rps:{row['id']}:refund:{uid}","rps:refund",row["wager"])
            await c.execute("DELETE FROM rc_rps_duels WHERE id=$1",row["id"])
            return "Challenge cancelled."
        await self.run(interaction,action)

    @duel.command(name="move",description="Submit a private move")
    @app_commands.choices(choice=[app_commands.Choice(name=x,value=x) for x in ("rock","paper","scissors")])
    async def move(self,interaction:discord.Interaction,match_id:str,choice:app_commands.Choice[str]):
        async def action(c):
            row=await self.find(c,interaction,parse_id(match_id))
            if not row["accepted"]:
                raise EconomyError("Challenge not accepted.")
            first=interaction.user.id==row["challenger"]
            if row["first_move" if first else "second_move"]:
                raise EconomyError("Move already locked.")
            if first:
                await c.execute("UPDATE rc_rps_duels SET first_move=$2 WHERE id=$1",row["id"],choice.value)
            else:
                await c.execute("UPDATE rc_rps_duels SET second_move=$2 WHERE id=$1",row["id"],choice.value)
            a=choice.value if first else row["first_move"]
            b=row["second_move"] if first else choice.value
            if a and b:
                moves=("rock","paper","scissors")
                diff=(moves.index(a)-moves.index(b))%3
                db=self.bot.get_cog("Economy").db
                if row["wager"]:
                    payouts={row["challenger"]:row["wager"]*(1 if diff==0 else 2 if diff==1 else 0),row["opponent"]:row["wager"]*(1 if diff==0 else 2 if diff==2 else 0)}
                    for uid in sorted(payouts):
                        await db.payout(c,row["guild_id"],uid,f"rps:{row['id']}:result:{uid}","rps:result",payouts[uid])
                await c.execute("UPDATE rc_rps_duels SET settled=true,expires=now()+interval '1 day' WHERE id=$1",row["id"])
            return "Move locked. Use /rpsduel result to check the outcome."
        await self.run(interaction,action,private=True)

    @duel.command(name="result",description="View the outcome once both players submit")
    async def result(self,interaction:discord.Interaction,match_id:str):
        async def action(c):
            row=await self.find(c,interaction,parse_id(match_id))
            a,b=row["first_move"],row["second_move"]
            if not a or not b:
                return "Waiting for both moves."
            moves=("rock","paper","scissors")
            diff=(moves.index(a)-moves.index(b))%3
            winner="Tie" if diff==0 else f"<@{row['challenger'] if diff==1 else row['opponent']}> wins"
            return f"Challenger: {a} | Opponent: {b}. {winner}."
        await self.run(interaction,action)

def parse_id(value):
    if not value.isascii() or not value.isdecimal() or len(value)>19 or not 0<int(value)<2**63:
        raise EconomyError("Invalid match ID.")
    return int(value)

async def setup(bot):
    await bot.add_cog(RPSDuel(bot))

