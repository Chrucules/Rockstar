import discord
from utils.embeds import branded_embed
from discord import app_commands
from discord.ext import commands
from utils.progression import BADGES, refresh

class Achievements(commands.Cog):
    def __init__(self,bot):
        self.bot=bot

    @app_commands.command(description="View permanent achievements and your current progress")
    @app_commands.guild_only()
    async def achievements(self,interaction:discord.Interaction):
        await interaction.response.defer(ephemeral=False)
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await interaction.followup.send("Economy unavailable.",ephemeral=False,allowed_mentions=discord.AllowedMentions.none())
            return
        g,u=interaction.guild_id,interaction.user.id
        # Do not hold an account row lock while reading lazy-created asset tables.
        async with economy.db.pool.acquire() as c,c.transaction():
            values,owned=await refresh(c,g,u)
        lines=[]
        for key,(description,target) in BADGES.items():
            state=f"🏆 Unlocked <t:{int(owned[key].timestamp())}:D>" if key in owned else f"🔒 {min(values[key],target):,}/{target:,}"
            lines.append(f"**{key.title()}** — {description}\n{state}")
        body=f"**{len(owned)}/{len(BADGES)} unlocked**\n\n"+"\n\n".join(lines)
        await interaction.followup.send(embed=branded_embed(section="Economy", title="⭐ Rockstar Achievements",description=body,color=0xFFD700),ephemeral=False,allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(description="Equip an unlocked achievement as your economy profile title")
    @app_commands.guild_only()
    @app_commands.choices(title=[app_commands.Choice(name=k.title(),value=k) for k in BADGES]+[app_commands.Choice(name="None",value="none")])
    async def profiletitle(self,interaction:discord.Interaction,title:app_commands.Choice[str]):
        await interaction.response.defer(ephemeral=False)
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await interaction.followup.send("Economy unavailable.",ephemeral=False,allowed_mentions=discord.AllowedMentions.none())
            return
        g,u=interaction.guild_id,interaction.user.id
        async with economy.db.pool.acquire() as c,c.transaction():
            if title.value=="none":
                await c.execute("DELETE FROM rc_profile_titles WHERE guild_id=$1 AND user_id=$2",g,u)
                body="Profile title removed."
            else:
                _,owned=await refresh(c,g,u)
                if title.value not in owned:
                    body="Unlock that achievement first using /achievements."
                else:
                    await c.execute("""INSERT INTO rc_profile_titles(guild_id,user_id,badge) VALUES($1,$2,$3)
                        ON CONFLICT(guild_id,user_id) DO UPDATE SET badge=EXCLUDED.badge""",g,u,title.value)
                    body=f"Equipped **{title.value.title()}**. View it with /profile."
        await interaction.followup.send(body,ephemeral=False,allowed_mentions=discord.AllowedMentions.none())

async def setup(bot):
    await bot.add_cog(Achievements(bot))
