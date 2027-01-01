import secrets
import discord
from discord.ext import commands
from discord import app_commands
from utils.database import Database, EconomyError
from utils.embeds import section_helpers
from utils.dm_commands import DmAccounts
create_embed, success, error, info = section_helpers("Economy")

class Economy(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = Database()
        self.dm_accounts = DmAccounts(bot)

    async def cog_load(self):
        await self.db.open()

    async def cog_unload(self):
        await self.db.close()

    async def reply(self, interaction, action, section="Economy", *, private=False):
        create_embed, _, error, _ = section_helpers(section)
        await interaction.response.defer(ephemeral=private)
        try:
            message = await action()
        except EconomyError as exc:
            await interaction.followup.send(embed=error(str(exc)), ephemeral=private,allowed_mentions=discord.AllowedMentions.none())
        else:
            await interaction.followup.send(embed=create_embed(section, message), ephemeral=private,allowed_mentions=discord.AllowedMentions.none())

    def account_context(self, interaction, guild_id, body):
        if interaction.guild_id is None:
            guild = self.bot.get_guild(guild_id)
            name = discord.utils.escape_markdown(discord.utils.escape_mentions(guild.name)) if guild else str(guild_id)
            return f"Server: **{name}** (`{guild_id}`)\n\n{body}"
        return body

    @app_commands.command(name="balance", description="View your Rockstar Credits")
    @app_commands.describe(server_id="Optional: select a shared server for DM economy commands")
    async def balance(self, interaction: discord.Interaction, server_id: str = None):
        async def action():
            if server_id is not None:
                if interaction.guild_id is not None:
                    raise EconomyError("The server_id option is only available in Rockstar DMs.")
                await self.dm_accounts.select(interaction.user.id, server_id.strip())
            g,u=await self.dm_accounts.resolve(interaction),interaction.user.id
            row = await self.db.balance(g,u)
            async with self.db.pool.acquire() as c:
                pending=await c.fetchval("SELECT coalesce(sum(amount),0) FROM rc_pending_payouts WHERE guild_id=$1 AND user_id=$2",g,u)
                frozen=await c.fetchval("SELECT frozen FROM rc_account_controls WHERE guild_id=$1 AND user_id=$2",g,u)
                maintenance=await c.fetchval("SELECT maintenance FROM rc_economy_controls WHERE guild_id=$1",g)
            body=f"Wallet: **{row['wallet']:,} RC**\nBank: **{row['bank']:,} RC**\nTotal: **{row['wallet']+row['bank']:,} RC**\nReserved payouts: **{int(pending):,} RC**"
            if frozen:
                body+="\nOutgoing transactions are frozen."
            if maintenance:
                body+="\nEconomy maintenance is active."
            return self.account_context(interaction, g, body)
        await self.reply(interaction, action)

    async def move(self, interaction, amount, deposit):
        async def action():
            g = await self.dm_accounts.resolve(interaction)
            wallet, bank = await self.db.move(g, interaction.user.id, str(interaction.id), amount, deposit)
            return self.account_context(interaction, g, f"Wallet: **{wallet:,} RC**\nBank: **{bank:,} RC**")
        await self.reply(interaction, action, section="Banking")

    @app_commands.command(name="deposit", description="Move credits into your bank")
    async def deposit(self, interaction: discord.Interaction, amount: app_commands.Range[int, 1, 1000000000]):
        await self.move(interaction, amount, True)

    @app_commands.command(name="withdraw", description="Move credits into your wallet")
    async def withdraw(self, interaction: discord.Interaction, amount: app_commands.Range[int, 1, 1000000000]):
        await self.move(interaction, amount, False)

    @app_commands.command(name="pay", description="Pay a member using wallet credits first, then bank credits")
    @app_commands.guild_only()
    async def pay(self, interaction: discord.Interaction, member: discord.Member, amount: app_commands.Range[int, 1, 1000000000]):
        async def action():
            if member.bot:
                raise EconomyError("Bots cannot receive credits.")
            overflow=await self.db.pay(interaction.guild_id, interaction.user.id, member.id, str(interaction.id), amount)
            result=f"Transferred **{amount:,} RC** to {member.mention}.\nFunds are taken from your wallet first, then bank."
            if overflow:
                result+=f"\n**{overflow:,} RC** is reserved for the recipient because their wallet is full. They can use /claimpayouts after making space."
            return result
        await self.reply(interaction, action, section="Banking")

    async def reward(self, interaction, kind, amount, seconds):
        async def action():
            g = await self.dm_accounts.resolve(interaction)
            await self.db.reward(g, interaction.user.id, str(interaction.id), kind, amount, seconds)
            return self.account_context(interaction, g, f"You earned **{amount:,} RC**. Wallet overflow is preserved for /claimpayouts.")
        await self.reply(interaction, action)

    @app_commands.command(name="daily", description="Claim your daily credits")
    async def daily(self, interaction: discord.Interaction):
        await self.reward(interaction, "daily", 1000, 86400)

    @app_commands.command(name="weekly", description="Claim your weekly credits")
    async def weekly(self, interaction: discord.Interaction):
        await self.reward(interaction, "weekly", 10000, 604800)

    @app_commands.command(name="work", description="Earn fictional credits by working")
    async def work(self, interaction: discord.Interaction):
        await self.reward(interaction, "work", 500+secrets.randbelow(1501), 3600)

    @app_commands.command(name="beg", description="Claim a small credit reward")
    async def beg(self, interaction: discord.Interaction):
        await self.reward(interaction, "beg", 50+secrets.randbelow(201), 1800)

    @app_commands.command(name="transactionhistory", description="View your recent credit transactions")
    async def history(self, interaction: discord.Interaction):
        async def action():
            g = await self.dm_accounts.resolve(interaction)
            async with self.db.pool.acquire() as conn:
                rows = await conn.fetch("SELECT kind,wallet_delta,bank_delta FROM rc_ledger WHERE guild_id=$1 AND user_id=$2 ORDER BY created_at DESC LIMIT 15", g, interaction.user.id)
            body = "\n".join(f"{r['kind']}: wallet {r['wallet_delta']:+,}, bank {r['bank_delta']:+,}" for r in rows) or "No transactions yet."
            return self.account_context(interaction, g, body)
        await self.reply(interaction, action, section="Banking",private=True)

    @app_commands.command(description="Claim pending game payouts into available wallet space")
    async def claimpayouts(self,interaction:discord.Interaction):
        async def action():
            g = await self.dm_accounts.resolve(interaction)
            claimed,remaining=await self.db.claim_payouts(g,interaction.user.id,str(interaction.id))
            return self.account_context(interaction, g, f"Claimed: {claimed:,} RC | Pending: {remaining:,} RC")
        await self.reply(interaction,action)

async def setup(bot):
    await bot.add_cog(Economy(bot))


