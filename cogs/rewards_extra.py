import secrets
import discord
from discord import app_commands
from discord.ext import commands
from utils.database import EconomyError

class RewardsExtra(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def run(self, interaction, action):
        await interaction.response.defer(ephemeral=True)
        economy = self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await interaction.followup.send("Economy unavailable.", ephemeral=True)
            return
        try:
            result = await action(economy.db)
        except EconomyError as exc:
            result = str(exc)
        await interaction.followup.send(embed=discord.Embed(title="⭐ Rockstar Economy", description=result, color=0xFFD700), ephemeral=True)

    @app_commands.command(description="Attempt a fictional risky mission")
    @app_commands.guild_only()
    async def crime(self, interaction: discord.Interaction):
        async def action(db):
            g,u = interaction.guild_id,interaction.user.id
            async with db.pool.acquire() as conn, conn.transaction():
                row = await db.account(conn,g,u)
                ready = await conn.fetchval("""INSERT INTO rc_cooldowns(guild_id,user_id,reward,available_at)
                    VALUES($1,$2,'crime',now()+interval '2 hours')
                    ON CONFLICT(guild_id,user_id,reward) DO UPDATE SET available_at=EXCLUDED.available_at
                    WHERE rc_cooldowns.available_at<=now() RETURNING available_at""",g,u)
                if ready is None:
                    raise EconomyError("Mission is on cooldown.")
                success = secrets.randbelow(100)<55
                delta = min(1000+secrets.randbelow(2001),1000000000-row["wallet"]) if success else -min(row["wallet"],500+secrets.randbelow(501))
                await db.change(conn,g,u,str(interaction.id),"crime",delta)
                return f"Mission {'successful' if success else 'failed'}: {delta:+,} RC."
        await self.run(interaction,action)

    @app_commands.command(description="Claim a daily quest for completing three work sessions")
    @app_commands.guild_only()
    async def quests(self, interaction: discord.Interaction):
        async def action(db):
            g,u=interaction.guild_id,interaction.user.id
            async with db.pool.acquire() as conn, conn.transaction():
                await db.account(conn,g,u)
                day=await conn.fetchval("SELECT (now() AT TIME ZONE 'UTC')::date")
                count=await conn.fetchval("""SELECT count(*) FROM rc_ledger WHERE guild_id=$1 AND user_id=$2
                    AND kind='work' AND (created_at AT TIME ZONE 'UTC')::date=$3""",g,u,day)
                if count<3:
                    return f"Daily quest: complete 3 work sessions. Progress: {count}/3. Reward: 2,500 RC."
                op=f"quest:work:{g}:{u}:{day}"
                await db.change(conn,g,u,op,"quest",2500)
                return "Daily quest completed! Earned 2,500 RC."
        await self.run(interaction,action)

    @app_commands.command(description="View your fictional economy profile")
    @app_commands.guild_only()
    async def profile(self, interaction: discord.Interaction):
        async def action(db):
            row=await db.balance(interaction.guild_id,interaction.user.id)
            async with db.pool.acquire() as conn:
                count=await conn.fetchval("SELECT count(*) FROM rc_ledger WHERE guild_id=$1 AND user_id=$2",interaction.guild_id,interaction.user.id)
            return f"**{interaction.user.display_name}**\nWallet: {row['wallet']:,} RC\nBank: {row['bank']:,} RC\nTransactions: {count:,}"
        await self.run(interaction,action)

async def setup(bot):
    await bot.add_cog(RewardsExtra(bot))
