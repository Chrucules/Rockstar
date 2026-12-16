import discord
from discord import app_commands
from discord.ext import commands

BADGES = {"millionaire":"Hold 1 million RC","billionaire":"Hold 1 billion RC","merchant":"Complete 10 shop purchases","rockstar":"Complete 100 work sessions"}

class Achievements(commands.Cog):
    def __init__(self,bot):
        self.bot=bot

    @app_commands.command(description="Unlock and view permanent economy achievement badges")
    @app_commands.guild_only()
    async def achievements(self,interaction:discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await interaction.followup.send("Economy unavailable.",ephemeral=True)
            return
        db=economy.db
        g,u=interaction.guild_id,interaction.user.id
        async with db.pool.acquire() as c,c.transaction():
            await c.execute("SELECT pg_advisory_xact_lock(748291036)")
            await c.execute("""CREATE TABLE IF NOT EXISTS rc_achievements (
                guild_id BIGINT NOT NULL,user_id BIGINT NOT NULL,badge TEXT NOT NULL,
                unlocked_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                PRIMARY KEY(guild_id,user_id,badge))""")
            row=await db.account(c,g,u)
            total=row["wallet"]+row["bank"]
            purchases=await c.fetchval("SELECT count(*) FROM rc_ledger WHERE guild_id=$1 AND user_id=$2 AND kind='shop:buy'",g,u)
            work=await c.fetchval("SELECT count(*) FROM rc_ledger WHERE guild_id=$1 AND user_id=$2 AND kind='work'",g,u)
            eligible={"millionaire":total>=1000000,"billionaire":total>=1000000000,"merchant":purchases>=10,"rockstar":work>=100}
            for badge,earned in eligible.items():
                if earned:
                    await c.execute("INSERT INTO rc_achievements(guild_id,user_id,badge) VALUES($1,$2,$3) ON CONFLICT DO NOTHING",g,u,badge)
            rows=await c.fetch("SELECT badge FROM rc_achievements WHERE guild_id=$1 AND user_id=$2",g,u)
            owned={r["badge"] for r in rows}
        body="\n".join(("🏆" if k in owned else "🔒")+f" **{k.title()}** — {v}" for k,v in BADGES.items())
        await interaction.followup.send(embed=discord.Embed(title="⭐ Rockstar Achievements",description=body,color=0xFFD700),ephemeral=True)

async def setup(bot):
    await bot.add_cog(Achievements(bot))
