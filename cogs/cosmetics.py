"""Optional, non-transferable cosmetic Discord role unlocks."""
import discord
from utils.embeds import branded_embed
from discord import app_commands
from discord.ext import commands

from utils.database import EconomyError

SCHEMA = """
CREATE TABLE IF NOT EXISTS rc_cosmetic_roles (
    guild_id BIGINT NOT NULL, role_id BIGINT NOT NULL,
    price BIGINT NOT NULL CHECK(price BETWEEN 1 AND 1000000000),
    enabled BOOLEAN NOT NULL DEFAULT TRUE, PRIMARY KEY(guild_id,role_id));
CREATE TABLE IF NOT EXISTS rc_cosmetic_unlocks (
    guild_id BIGINT NOT NULL,user_id BIGINT NOT NULL,role_id BIGINT NOT NULL,
    purchased_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY(guild_id,user_id,role_id),
    FOREIGN KEY(guild_id,role_id) REFERENCES rc_cosmetic_roles(guild_id,role_id));
"""

def check_role(guild, role):
    """Only plain display roles assignable by the bot are eligible."""
    if (role is None or role.is_default() or role.managed or role.permissions.value
            or guild.me is None or not guild.me.guild_permissions.manage_roles
            or not guild.me.top_role > role):
        raise EconomyError("Choose a manageable display role with no permissions.")
    # Cosmetic roles must not grant or deny special channel access.
    if any(channel.overwrites_for(role).pair()[0].value or channel.overwrites_for(role).pair()[1].value
           for channel in guild.channels):
        raise EconomyError("This role has channel-specific permissions and is not cosmetic.")

class Cosmetics(commands.Cog):
    cosmetic = app_commands.Group(name="cosmetic",description="Unlock and equip cosmetic display roles",guild_only=True)

    def __init__(self, bot):
        self.bot=bot

    async def run(self,i,action, *, private=False):
        await i.response.defer(ephemeral=private)
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await i.followup.send("Economy unavailable.",ephemeral=private,allowed_mentions=discord.AllowedMentions.none())
            return
        db=economy.db
        try:
            async with db.pool.acquire() as c,c.transaction():
                await c.execute("SELECT pg_advisory_xact_lock(748291042)")
                await c.execute(SCHEMA)
                result=await action(db,c,i.guild_id,i.user.id)
            # Discord role operations happen after the database transaction.
            if callable(result):
                result=await result()
        except EconomyError as exc:
            result=str(exc)
        except discord.Forbidden:
            result="Rockstar cannot manage that role. Any purchased unlock is preserved."
        except discord.HTTPException:
            result="Discord could not update the role. Try again; any purchased unlock is preserved."
        await i.followup.send(embed=branded_embed(section="Marketplace", title="⭐ Rockstar Cosmetics",description=result,color=0xFFD700),
                               ephemeral=private,allowed_mentions=discord.AllowedMentions.none())

    @cosmetic.command(name="configure",description="Server manager: list an existing cosmetic role for RC")
    @app_commands.checks.has_permissions(manage_roles=True,manage_guild=True)
    async def configure(self,interaction:discord.Interaction,role:discord.Role,
                        price:app_commands.Range[int,1,1000000000]):
        async def action(db,c,g,u):
            check_role(interaction.guild,role)
            if interaction.guild.owner_id!=u and not interaction.user.top_role>role:
                raise EconomyError("That role is not below your highest role.")
            await c.execute("""INSERT INTO rc_cosmetic_roles(guild_id,role_id,price)
                VALUES($1,$2,$3) ON CONFLICT(guild_id,role_id) DO UPDATE SET price=$3,enabled=TRUE""",g,role.id,price)
            return f"Listed <@&{role.id}> for {price:,} RC. Previous unlocks remain valid."
        await self.run(interaction,action,private=True)

    @cosmetic.command(name="disable",description="Server manager: stop selling and equipping a listed role")
    @app_commands.checks.has_permissions(manage_roles=True,manage_guild=True)
    async def disable(self,interaction:discord.Interaction,role:discord.Role):
        async def action(db,c,g,u):
            if interaction.guild.owner_id!=u and not interaction.user.top_role>role:
                raise EconomyError("That role is not below your highest role.")
            updated=await c.fetchval("UPDATE rc_cosmetic_roles SET enabled=FALSE WHERE guild_id=$1 AND role_id=$2 RETURNING role_id",g,role.id)
            if updated is None:
                raise EconomyError("That role is not listed.")
            return "Role listing disabled. Existing unlocks and already-equipped roles are preserved."
        await self.run(interaction,action,private=True)

    @cosmetic.command(name="shop",description="Browse roles and see your purchased unlocks")
    async def shop(self,interaction:discord.Interaction,page:app_commands.Range[int,1,10000]=1):
        async def action(db,c,g,u):
            rows=await c.fetch("""SELECT r.role_id,r.price,r.enabled,u.role_id IS NOT NULL AS owned
                FROM rc_cosmetic_roles r LEFT JOIN rc_cosmetic_unlocks u
                ON r.guild_id=u.guild_id AND r.role_id=u.role_id AND u.user_id=$2
                WHERE r.guild_id=$1 AND (r.enabled OR u.role_id IS NOT NULL)
                ORDER BY r.role_id LIMIT 21 OFFSET $3""",g,u,(page-1)*20)
            lines=[]
            for row in rows[:20]:
                role=interaction.guild.get_role(row["role_id"])
                if role is None:
                    continue
                lines.append(f"<@&{role.id}> — "+("Unlocked" if row["owned"] else f"{row['price']:,} RC")+(" · Disabled" if not row["enabled"] else ""))
            return ("\n".join(lines) or "No available cosmetic roles on this page.")+f"\nPage {page}"+(" · More available" if len(rows)>20 else "")
        await self.run(interaction,action)

    @cosmetic.command(name="buy",description="Permanently unlock a listed display role with fictional credits")
    @app_commands.describe(price="Confirm the listed RC price from /cosmetic shop")
    async def buy(self,interaction:discord.Interaction,role:discord.Role,
                  price:app_commands.Range[int,1,1000000000]):
        async def action(db,c,g,u):
            check_role(interaction.guild,role)
            listed=await c.fetchval("SELECT price FROM rc_cosmetic_roles WHERE guild_id=$1 AND role_id=$2 AND enabled",g,role.id)
            if listed is None or listed!=price:
                raise EconomyError("Role is unavailable or its price changed; review /cosmetic shop.")
            if await c.fetchval("SELECT 1 FROM rc_cosmetic_unlocks WHERE guild_id=$1 AND user_id=$2 AND role_id=$3",g,u,role.id):
                raise EconomyError("Already unlocked. Use /cosmetic equip.")
            await db.change(c,g,u,str(interaction.id),"cosmetic:buy",-price)
            await c.execute("INSERT INTO rc_cosmetic_unlocks(guild_id,user_id,role_id) VALUES($1,$2,$3)",g,u,role.id)
            return f"Unlocked <@&{role.id}> for {price:,} RC. Use /cosmetic equip whenever you want. Unlocks cannot be sold or transferred."
        await self.run(interaction,action)

    @cosmetic.command(name="equip",description="Equip a cosmetic role you have unlocked")
    async def equip(self,interaction:discord.Interaction,role:discord.Role):
        async def action(db,c,g,u):
            check_role(interaction.guild,role)
            owned=await c.fetchval("""SELECT 1 FROM rc_cosmetic_roles r JOIN rc_cosmetic_unlocks x
                USING(guild_id,role_id) WHERE r.guild_id=$1 AND x.user_id=$2 AND r.role_id=$3 AND r.enabled""",g,u,role.id)
            if not owned:
                raise EconomyError("This role is not unlocked or the listing is disabled.")
            async def equip_role():
                # Recheck cached role and overwrites just before the API call.
                live=interaction.guild.get_role(role.id)
                check_role(interaction.guild,live)
                await interaction.user.add_roles(live,reason="Rockstar purchased cosmetic role")
                return f"Equipped <@&{role.id}>."
            return equip_role
        await self.run(interaction,action)

    @cosmetic.command(name="unequip",description="Remove a cosmetic role you have unlocked")
    async def unequip(self,interaction:discord.Interaction,role:discord.Role):
        async def action(db,c,g,u):
            if not await c.fetchval("SELECT 1 FROM rc_cosmetic_unlocks WHERE guild_id=$1 AND user_id=$2 AND role_id=$3",g,u,role.id):
                raise EconomyError("You do not own this cosmetic unlock.")
            async def remove_role():
                await interaction.user.remove_roles(role,reason="Rockstar cosmetic unequip")
                return "Cosmetic role removed. Your permanent unlock remains."
            return remove_role
        await self.run(interaction,action)

async def setup(bot):
    await bot.add_cog(Cosmetics(bot))

