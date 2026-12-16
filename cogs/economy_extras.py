import discord
from discord import app_commands
from discord.ext import commands
from utils.database import EconomyError
from utils.embeds import create_embed, error

class EconomyExtras(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(description="View the richest Rockstar players in this server")
    @app_commands.guild_only()
    async def leaderboard(self, interaction: discord.Interaction):
        await interaction.response.defer()
        economy = self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await interaction.followup.send(embed=error("Economy unavailable."))
            return
        async with economy.db.pool.acquire() as conn:
            rows = await conn.fetch("SELECT user_id,wallet+bank AS total FROM rc_accounts WHERE guild_id=$1 ORDER BY total DESC,user_id LIMIT 10", interaction.guild_id)
        body = "\n".join(f"{i}. <@{r['user_id']}> — {r['total']:,} RC" for i,r in enumerate(rows,1))
        await interaction.followup.send(embed=create_embed("Leaderboard",body or "No accounts yet."), allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(description="View your wallet and bank net worth")
    @app_commands.guild_only()
    async def networth(self, interaction: discord.Interaction):
        economy = self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await interaction.response.send_message(embed=error("Economy unavailable."),ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        row = await economy.db.balance(interaction.guild_id,interaction.user.id)
        await interaction.followup.send(embed=create_embed("Net worth",f"**{row['wallet']+row['bank']:,} RC** in wallet and bank."),ephemeral=True)

    @app_commands.command(description="View your settled instant casino results")
    @app_commands.guild_only()
    async def gamblestats(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        economy = self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await interaction.followup.send(embed=error("Economy unavailable."),ephemeral=True)
            return
        async with economy.db.pool.acquire() as conn:
            rows = await conn.fetch("""SELECT split_part(kind,':',1) AS game,
                count(*) FILTER (WHERE kind LIKE '%:stake') AS played,
                -sum(wallet_delta) FILTER (WHERE kind LIKE '%:stake') AS wagered,
                sum(wallet_delta) AS net FROM rc_ledger
                WHERE guild_id=$1 AND user_id=$2 AND kind IN
                ('coinflip:stake','coinflip:result','dice:stake','dice:result','slots:stake','slots:result','rps:stake','rps:result')
                GROUP BY 1 ORDER BY 1""",interaction.guild_id,interaction.user.id)
        body = "\n".join(f"{r['game']}: {r['played']} played | {r['wagered']:,} RC wagered | {r['net']:+,} RC net" for r in rows)
        await interaction.followup.send(embed=create_embed("Casino statistics",body or "No games yet."),ephemeral=True)

async def setup(bot):
    await bot.add_cog(EconomyExtras(bot))
