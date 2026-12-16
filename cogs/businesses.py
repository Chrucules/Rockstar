import discord
from discord import app_commands
from discord.ext import commands
from utils.database import EconomyError

CATALOG = {"lemonade": (5000,250), "foodtruck": (15000,650), "coffee": (25000,1000), "restaurant": (100000,3500), "dealership": (250000,8000), "hotel": (500000,15000), "mall": (1500000,35000), "corporation": (5000000,100000), "technology": (25000000,400000)}

class Businesses(commands.Cog):
    business = app_commands.Group(name="business",description="Own fictional businesses",guild_only=True)
    def __init__(self,bot):
        self.bot=bot

    async def run(self,interaction,action):
        await interaction.response.defer(ephemeral=True)
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await interaction.followup.send("Economy unavailable.",ephemeral=True)
            return
        db=economy.db
        try:
            async with db.pool.acquire() as conn, conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock(748291032)")
                await conn.execute("""CREATE TABLE IF NOT EXISTS rc_businesses (
                    guild_id BIGINT NOT NULL,user_id BIGINT NOT NULL,kind TEXT NOT NULL,
                    collected_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    PRIMARY KEY(guild_id,user_id,kind))""")
                result=await action(db,conn,interaction.guild_id,interaction.user.id)
        except EconomyError as exc:
            result=str(exc)
        await interaction.followup.send(embed=discord.Embed(title="⭐ Rockstar Businesses",description=result,color=0xFFD700),ephemeral=True)

    @business.command(name="shop",description="View available businesses and daily income")
    async def shop(self,interaction:discord.Interaction):
        body="\n".join(f"**{k}** — {p:,} RC | {r:,} RC/day" for k,(p,r) in CATALOG.items())
        await interaction.response.send_message(embed=discord.Embed(title="⭐ Business shop",description=body,color=0xFFD700),ephemeral=True)

    @business.command(name="buy",description="Purchase one business of a given type")
    @app_commands.choices(kind=[app_commands.Choice(name=k,value=k) for k in CATALOG])
    async def buy(self,interaction:discord.Interaction,kind:app_commands.Choice[str]):
        async def action(db,conn,g,u):
            k=kind.value
            row=await conn.fetchval("INSERT INTO rc_businesses(guild_id,user_id,kind) VALUES($1,$2,$3) ON CONFLICT DO NOTHING RETURNING kind",g,u,k)
            if row is None:
                raise EconomyError("You already own this business.")
            await db.change(conn,g,u,str(interaction.id),"business:buy",-CATALOG[k][0])
            return f"Purchased **{k}** for {CATALOG[k][0]:,} RC."
        await self.run(interaction,action)

    @business.command(name="list",description="View your businesses")
    async def owned(self,interaction:discord.Interaction):
        async def action(db,conn,g,u):
            rows=await conn.fetch("SELECT kind FROM rc_businesses WHERE guild_id=$1 AND user_id=$2 ORDER BY kind",g,u)
            return "\n".join(f"{r['kind']} — {CATALOG[r['kind']][1]:,} RC/day" for r in rows) or "You own no businesses."
        await self.run(interaction,action)

    @business.command(name="collect",description="Collect accrued income, capped at seven days per business")
    async def collect(self,interaction:discord.Interaction):
        async def action(db,conn,g,u):
            rows=await conn.fetch("SELECT kind,LEAST(604800,GREATEST(0,EXTRACT(EPOCH FROM now()-collected_at)))::bigint AS seconds FROM rc_businesses WHERE guild_id=$1 AND user_id=$2 FOR UPDATE",g,u)
            total=0
            for r in rows:
                rate=CATALOG[r['kind']][1]
                earned=r['seconds']*rate//86400
                if earned:
                    total+=earned
                    await conn.execute("UPDATE rc_businesses SET collected_at=now()-($4::double precision*interval '1 second') WHERE guild_id=$1 AND user_id=$2 AND kind=$3",g,u,r['kind'],float(r['seconds']-earned*86400/rate))
            if not total:
                raise EconomyError("No whole credits available yet.")
            await db.change(conn,g,u,str(interaction.id),"business:income",total)
            return f"Collected **{total:,} RC**."
        await self.run(interaction,action)

async def setup(bot):
    await bot.add_cog(Businesses(bot))
