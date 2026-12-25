import discord
from utils.embeds import branded_embed
from discord import app_commands
from discord.ext import commands

class CasinoControls(commands.Cog):
    casino=app_commands.Group(name="casino",description="Casino information and controls",guild_only=True)
    def __init__(self,bot):
        self.bot=bot

    async def run(self,i,action, *, private=True):
        await i.response.defer(ephemeral=private)
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await i.followup.send("Economy unavailable.",ephemeral=private,allowed_mentions=discord.AllowedMentions.none())
            return
        async with economy.db.pool.acquire() as c,c.transaction():
            body=await action(c,i.guild_id,i.user.id)
        await i.followup.send(embed=branded_embed(section="Casino", title="⭐ Casino",description=body,color=0xFFD700),ephemeral=private,allowed_mentions=discord.AllowedMentions.none())

    @casino.command(name="limits",description="View or lower your daily wagering limit")
    async def limits(self,interaction:discord.Interaction,daily:app_commands.Range[int,0,10000000]=None):
        async def action(c,g,u):
            await c.execute("INSERT INTO rc_casino_limits(guild_id,user_id) VALUES($1,$2) ON CONFLICT DO NOTHING",g,u)
            row=await c.fetchrow("SELECT * FROM rc_casino_limits WHERE guild_id=$1 AND user_id=$2 FOR UPDATE",g,u)
            if daily is not None:
                if daily>row["daily_limit"]:
                    return "Limit increases are not supported yet."
                await c.execute("UPDATE rc_casino_limits SET daily_limit=$3 WHERE guild_id=$1 AND user_id=$2",g,u,daily)
            return f"Daily limit: {daily if daily is not None else row['daily_limit']:,} RC. Resets at midnight UTC."
        await self.run(interaction,action)

    @casino.command(name="exclude",description="Block your new casino wagers for a chosen period")
    async def exclude(self,interaction:discord.Interaction,days:app_commands.Range[int,1,365]):
        async def action(c,g,u):
            until=await c.fetchval("""INSERT INTO rc_casino_limits(guild_id,user_id,excluded_until)
                VALUES($1,$2,now()+$3*interval '1 day')
                ON CONFLICT(guild_id,user_id) DO UPDATE SET excluded_until=greatest(rc_casino_limits.excluded_until,EXCLUDED.excluded_until)
                RETURNING excluded_until""",g,u,float(days))
            return f"New wagers blocked until <t:{int(until.timestamp())}:F>. Existing settlements remain available."
        await self.run(interaction,action)

    @casino.command(name="toggle",description="Enable or disable new wagers in this server")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def toggle(self,interaction:discord.Interaction,enabled:bool):
        async def action(c,g,u):
            await c.execute("INSERT INTO rc_casino_settings VALUES($1,$2) ON CONFLICT(guild_id) DO UPDATE SET enabled=EXCLUDED.enabled",g,enabled)
            return "New wagers enabled." if enabled else "New wagers disabled. Existing games may settle."
        await self.run(interaction,action)

    @casino.command(name="dashboard",description="View available casino games and server status")
    async def dashboard(self,interaction:discord.Interaction):
        async def action(c,g,u):
            enabled=await c.fetchval("SELECT enabled FROM rc_casino_settings WHERE guild_id=$1",g)
            return ("New wagers disabled." if enabled is False else "New wagers enabled.")+"\nWagers use wallet credits first, then bank credits. Returns go to your wallet (overflow is reserved).\n/coinflip • /coinflipduel • /dice • /slots • /rps • /rpsduel • /blackjack • /mines • /poker • /jackpot\n/gamblestats • /casinoresults • /gamehistory\n/casino limits • /casino exclude • /casino odds"
        await self.run(interaction,action,private=False)

    @casino.command(name="odds",description="Read casino payout and probability rules")
    async def odds(self,interaction:discord.Interaction):
        await interaction.response.send_message(embed=branded_embed(section="Casino", title="⭐ Casino odds",color=0xFFD700,description="Coinflip: 50% win, 2x return.\nDice: 1/6 win, 6x return.\nSlots: six equally likely symbols per reel; triples return 3/4/5/7/10/25x, exactly one pair returns 1x. Expected return 66.67%.\nBot RPS: 1/3 each win, tie, loss; returns 2x/1x/0x.\nBlackjack: dealer stands on 17; normal win 2x, natural 2.5x rounded down, tie 1x.\nMines: safe probability depends on remaining tiles; payout uses 97% of inverse survival probability, capped at 100 million RC; zero reveals returns stake.\nPoker: player versus player, no fixed win probability.\nJackpot: entry divided by total pot; fewer than two entrants refunded.\nAll returns include the original stake. Fictional RC only."),ephemeral=False,allowed_mentions=discord.AllowedMentions.none())

async def setup(bot):
    await bot.add_cog(CasinoControls(bot))

