import discord
from discord import app_commands
from discord.ext import commands
import config
from utils.database import EconomyError

class EconomyAdmin(commands.Cog):
    def __init__(self,bot):
        self.bot=bot

    async def adjust(self,i,member,amount,mode,reason):
        if i.user.id != config.OWNER_ID:
            await i.response.send_message("Owner only.",ephemeral=True)
            return
        if member.bot:
            await i.response.send_message("Choose a human member.",ephemeral=True)
            return
        await i.response.defer(ephemeral=True)
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await i.followup.send("Economy unavailable.",ephemeral=True)
            return
        db=economy.db
        try:
            async with db.pool.acquire() as c,c.transaction():
                await c.execute("""CREATE TABLE IF NOT EXISTS rc_owner_audit (
                    operation_id TEXT PRIMARY KEY, guild_id BIGINT NOT NULL,
                    owner_id BIGINT NOT NULL, user_id BIGINT NOT NULL,
                    action TEXT NOT NULL, reason TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
                g,u=i.guild_id,member.id
                row=await db.account(c,g,u)
                delta=amount-row["wallet"] if mode=="set" else amount if mode=="add" else -amount
                wallet,bank=await db.change(c,g,u,str(i.id),"owner:"+mode,delta)
                await c.execute("INSERT INTO rc_owner_audit(operation_id,guild_id,owner_id,user_id,action,reason) VALUES($1,$2,$3,$4,$5,$6)",str(i.id),g,i.user.id,u,mode,reason)
            body=f"Wallet: {wallet:,} RC | Bank: {bank:,} RC"
        except EconomyError as exc:
            body=str(exc)
        await i.followup.send(body,ephemeral=True)

    @app_commands.command(description="Owner only: set a member's wallet balance")
    @app_commands.guild_only()
    async def setbalance(self,interaction:discord.Interaction,member:discord.Member,amount:app_commands.Range[int,0,1000000000],reason:app_commands.Range[str,1,300]):
        await self.adjust(interaction,member,amount,"set",reason)

    @app_commands.command(description="Owner only: add fictional credits")
    @app_commands.guild_only()
    async def addbalance(self,interaction:discord.Interaction,member:discord.Member,amount:app_commands.Range[int,1,1000000000],reason:app_commands.Range[str,1,300]):
        await self.adjust(interaction,member,amount,"add",reason)

    @app_commands.command(description="Owner only: remove fictional credits")
    @app_commands.guild_only()
    async def removebalance(self,interaction:discord.Interaction,member:discord.Member,amount:app_commands.Range[int,1,1000000000],reason:app_commands.Range[str,1,300]):
        await self.adjust(interaction,member,amount,"remove",reason)

    @app_commands.command(description="Owner only: inspect a member's credit account")
    @app_commands.guild_only()
    async def inspectaccount(self,interaction:discord.Interaction,member:discord.Member):
        if interaction.user.id != config.OWNER_ID:
            await interaction.response.send_message("Owner only.",ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await interaction.followup.send("Economy unavailable.",ephemeral=True)
            return
        async with economy.db.pool.acquire() as c:
            row=await c.fetchrow("SELECT wallet,bank FROM rc_accounts WHERE guild_id=$1 AND user_id=$2",interaction.guild_id,member.id)
        await interaction.followup.send(f"Wallet: {row['wallet']:,} RC | Bank: {row['bank']:,} RC" if row else "No account.",ephemeral=True)

async def setup(bot):
    await bot.add_cog(EconomyAdmin(bot))
