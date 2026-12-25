"""Instant fictional-credit games; outcomes and settlement are atomic."""
import secrets
import discord
from discord import app_commands
from discord.ext import commands
from utils.database import EconomyError
from utils.embeds import section_helpers
create_embed, success, error, info = section_helpers("Casino")

class Casino(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def settle(self, interaction, wager, game, outcome):
        await interaction.response.defer(ephemeral=False)
        economy = self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await interaction.followup.send(embed=error("Economy unavailable."), ephemeral=False,allowed_mentions=discord.AllowedMentions.none())
            return
        db = economy.db
        try:
            async with db.pool.acquire() as conn, conn.transaction():
                guild, user = interaction.guild_id, interaction.user.id
                op = str(interaction.id)
                await db.stake(conn, guild, user, op+":stake", game+":stake", wager)
                result, payout = outcome()
                await db.payout(conn, guild, user, op+":result", game+":result", payout)
        except EconomyError as exc:
            await interaction.followup.send(embed=error(str(exc)), ephemeral=False,allowed_mentions=discord.AllowedMentions.none())
            return
        await interaction.followup.send(embed=create_embed(game.title(), f"{result}\nWager: {wager:,} RC\nReturn: {payout:,} RC\nNet: {payout-wager:+,} RC"), ephemeral=False,allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(description="Flip a fair coin for fictional credits")
    @app_commands.guild_only()
    @app_commands.choices(side=[app_commands.Choice(name=x,value=x) for x in ("heads","tails")])
    async def coinflip(self, interaction: discord.Interaction, wager: app_commands.Range[int,1,1000000], side: app_commands.Choice[str]):
        def outcome():
            result = secrets.choice(("heads","tails"))
            return result.title(), wager*2 if result == side.value else 0
        await self.settle(interaction,wager,"coinflip",outcome)

    @app_commands.command(description="Guess a fair six-sided die")
    @app_commands.guild_only()
    async def dice(self, interaction: discord.Interaction, wager: app_commands.Range[int,1,1000000], guess: app_commands.Range[int,1,6]):
        def outcome():
            result = secrets.randbelow(6)+1
            return f"Rolled {result}", wager*6 if result == guess else 0
        await self.settle(interaction,wager,"dice",outcome)

    @app_commands.command(description="Spin three independent reels; six equally likely symbols")
    @app_commands.guild_only()
    async def slots(self, interaction: discord.Interaction, wager: app_commands.Range[int,1,1000000]):
        def outcome():
            symbols = ("🍒","🍋","🍇","🔔","💎","7️⃣")
            reels = [secrets.randbelow(6) for _ in range(3)]
            multiplier = (3,4,5,7,10,25)[reels[0]] if len(set(reels)) == 1 else (1 if len(set(reels)) == 2 else 0)
            return " | ".join(symbols[i] for i in reels), wager*multiplier
        await self.settle(interaction,wager,"slots",outcome)

    @app_commands.command(description="Play rock paper scissors against Rockstar")
    @app_commands.guild_only()
    @app_commands.choices(choice=[app_commands.Choice(name=x,value=x) for x in ("rock","paper","scissors")])
    async def rps(self, interaction: discord.Interaction, choice: app_commands.Choice[str], wager: app_commands.Range[int,0,1000000] = 0):
        def outcome():
            moves = ("rock","paper","scissors")
            bot = secrets.randbelow(3)
            diff = (moves.index(choice.value)-bot)%3
            return f"Rockstar chose {moves[bot]}.", wager*(1 if diff==0 else 2 if diff==1 else 0)
        if wager == 0:
            result, _ = outcome()
            bot_move = result.split("chose ")[1].rstrip(".")
            moves = ("rock","paper","scissors")
            diff = (moves.index(choice.value)-moves.index(bot_move))%3
            await interaction.response.send_message(embed=create_embed("Rock Paper Scissors", result+" "+("Tie!" if diff==0 else "You win!" if diff==1 else "You lose!")), ephemeral=False,allowed_mentions=discord.AllowedMentions.none())
            return
        await self.settle(interaction,wager,"rps",outcome)

async def setup(bot):
    await bot.add_cog(Casino(bot))
