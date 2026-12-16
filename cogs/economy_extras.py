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

    async def casino_rows(self,interaction):
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            raise EconomyError("Economy unavailable.")
        async with economy.db.pool.acquire() as conn:
            return await conn.fetch("""SELECT l.operation_id,l.kind,l.created_at,
                CASE WHEN l.wallet_delta>=0 THEN coalesce(t.amount,l.wallet_delta+coalesce(p.amount,0)) ELSE l.wallet_delta END AS amount
                FROM rc_ledger l LEFT JOIN rc_payout_totals t USING(operation_id)
                LEFT JOIN rc_pending_payouts p USING(operation_id)
                WHERE l.guild_id=$1 AND l.user_id=$2
                AND split_part(l.kind,':',1) IN ('coinflip','dice','slots','rps','rpsduel','blackjack','mines','poker','jackpot')
                ORDER BY l.created_at DESC,l.operation_id DESC""",interaction.guild_id,interaction.user.id)

    @app_commands.command(description="View casino credit flows across all games")
    @app_commands.guild_only()
    async def gamblestats(self,interaction:discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        try:
            rows=await self.casino_rows(interaction)
        except EconomyError as exc:
            await interaction.followup.send(embed=error(str(exc)),ephemeral=True)
            return
        totals={}
        for r in rows:
            game=r["kind"].split(":")[0]
            if game=="rpsduel":
                game="rps"
            stat=totals.setdefault(game,[0,0,0])
            amount=r["amount"]
            stat[0]+=max(0,-amount)
            stat[1]+=max(0,amount)
            stat[2]+=int(r["kind"].endswith(":result"))
        body="\n".join(f"**{g.title()}** | Stakes {v[0]:,} | Returns {v[1]:,} | Net flow {v[1]-v[0]:+,} RC | Result records {v[2]}" for g,v in sorted(totals.items()))
        await interaction.followup.send(embed=create_embed("Casino statistics",(body or "No casino activity.")+"\n\nNet flow includes active stakes and refunds; it is not settled profit. Older overflow payouts may be understated."),ephemeral=True)

    @app_commands.command(description="View recent casino ledger activity")
    @app_commands.guild_only()
    async def gamehistory(self,interaction:discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        try:
            rows=await self.casino_rows(interaction)
        except EconomyError as exc:
            await interaction.followup.send(embed=error(str(exc)),ephemeral=True)
            return
        body="\n".join(f"<t:{int(r['created_at'].timestamp())}:R> | {r['kind']} | {r['amount']:+,} RC" for r in rows[:15])
        await interaction.followup.send(embed=create_embed("Casino activity",body or "No casino activity."),ephemeral=True)

async def setup(bot):
    await bot.add_cog(EconomyExtras(bot))
