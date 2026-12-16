import discord
from discord import app_commands
from discord.ext import commands
from utils.database import EconomyError

class RPSDuel(commands.Cog):
    duel=app_commands.Group(name="rpsduel",description="Challenge another player to free RPS",guild_only=True)
    def __init__(self,bot):
        self.bot=bot

    async def run(self,i,action):
        await i.response.defer(ephemeral=True)
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await i.followup.send("Economy unavailable.",ephemeral=True)
            return
        try:
            async with economy.db.pool.acquire() as c,c.transaction():
                await c.execute("SELECT pg_advisory_xact_lock(748291037)")
                await c.execute("""CREATE TABLE IF NOT EXISTS rc_rps_duels (
                    id BIGINT PRIMARY KEY,guild_id BIGINT NOT NULL,
                    challenger BIGINT NOT NULL,opponent BIGINT NOT NULL,
                    accepted BOOLEAN NOT NULL DEFAULT false,
                    first_move TEXT,second_move TEXT,
                    expires TIMESTAMPTZ NOT NULL DEFAULT now()+interval '5 minutes')""")
                await c.execute("DELETE FROM rc_rps_duels WHERE expires<=now()")
                body=await action(c)
        except EconomyError as exc:
            body=str(exc)
        await i.followup.send(body,ephemeral=True)

    async def find(self,c,i,match):
        row=await c.fetchrow("SELECT * FROM rc_rps_duels WHERE id=$1 AND guild_id=$2 FOR UPDATE",match,i.guild_id)
        if not row or i.user.id not in (row["challenger"],row["opponent"]):
            raise EconomyError("Challenge unavailable.")
        return row

    @duel.command(name="challenge",description="Create a free match with another player")
    async def challenge(self,interaction:discord.Interaction,member:discord.Member):
        async def action(c):
            if member.bot or member.id==interaction.user.id:
                raise EconomyError("Choose another human player.")
            await c.execute("INSERT INTO rc_rps_duels(id,guild_id,challenger,opponent) VALUES($1,$2,$3,$4)",interaction.id,interaction.guild_id,interaction.user.id,member.id)
            return f"Challenge created. Send {member.display_name} this match ID: {interaction.id}. Expires in five minutes."
        await self.run(interaction,action)

    @duel.command(name="accept",description="Accept a challenge")
    async def accept(self,interaction:discord.Interaction,match_id:str):
        async def action(c):
            row=await self.find(c,interaction,parse_id(match_id))
            if interaction.user.id!=row["opponent"]:
                raise EconomyError("Only the challenged player can accept.")
            await c.execute("UPDATE rc_rps_duels SET accepted=true WHERE id=$1",row["id"])
            return "Accepted. Both players can submit a private move."
        await self.run(interaction,action)

    @duel.command(name="decline",description="Cancel a challenge before moves are submitted")
    async def decline(self,interaction:discord.Interaction,match_id:str):
        async def action(c):
            row=await self.find(c,interaction,parse_id(match_id))
            if row["first_move"] or row["second_move"]:
                raise EconomyError("Moves already submitted.")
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
            return "Move locked. Use /rpsduel result to check the outcome."
        await self.run(interaction,action)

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
