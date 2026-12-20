import discord
from discord.ext import commands
import asyncio
import logging
from datetime import timedelta

from utils.embeds import success, error, create_embed
from utils.permissions import can_target


class Moderation(commands.Cog):

    def __init__(self, bot):
        self.bot = bot
        self.autorole = None
        self.ragebait_users = set()
        self.deleted_messages = {}
        self.edited_messages = {}


    # ==========================
    # MESSAGE TRACKING
    # ==========================

    @commands.Cog.listener()
    async def on_message_delete(self, message):

        if message.author.bot:
            return

        self.deleted_messages[message.channel.id] = message


    @commands.Cog.listener()
    async def on_message_edit(self, before, after):

        if before.author.bot:
            return

        self.edited_messages[before.channel.id] = (
            before,
            after
        )


    @commands.Cog.listener()
    async def on_message(self, message):

        if message.author.bot:
            return

        # Ragebait deletes messages silently
        if message.author.id in self.ragebait_users:

            try:
                await message.delete()

            except:
                pass


    # ==========================
    # AUTOROLE
    # ==========================

    @commands.Cog.listener()
    async def on_member_join(self, member):

        if self.autorole:

            role = member.guild.get_role(
                self.autorole
            )

            if role:
                await member.add_roles(role)



    @discord.app_commands.command(
        name="autorole",
        description="Set the automatic join role"
    )
    @commands.has_permissions(manage_roles=True)
    async def autorole(
        self,
        interaction,
        role: discord.Role
    ):

        self.autorole = role.id

        await interaction.response.send_message(
            embed=success(
                f"Autorole set to {role.mention}"
            )
        )



    @discord.app_commands.command(
        name="removeautorole",
        description="Remove automatic role"
    )
    @commands.has_permissions(manage_roles=True)
    async def removeautorole(
        self,
        interaction
    ):

        self.autorole = None

        await interaction.response.send_message(
            embed=success(
                "Autorole removed."
            )
        )



    # ==========================
    # MODERATION
    # ==========================


    @staticmethod
    def role_error(guild, moderator, role):
        if role.is_default() or role.managed:
            return "That role cannot be assigned manually."
        if not moderator.guild_permissions.manage_roles:
            return "You need the Manage Roles permission."
        me = guild.me
        if me is None or not me.guild_permissions.manage_roles:
            return "I need the Manage Roles permission."
        if role >= me.top_role:
            return "That role is equal to or higher than my highest role."
        if moderator.id != guild.owner_id and role >= moderator.top_role:
            return "That role is equal to or higher than your highest role."
        if (not moderator.guild_permissions.administrator
                and role.permissions.value & ~moderator.guild_permissions.value):
            return "You cannot assign a role with permissions you do not have."
        return None


    @staticmethod
    def resolve_role(guild, query):
        query = query.strip()
        if not query:
            return None, "Enter part of a role name or choose a suggestion."
        role_id = query[3:-1] if query.startswith("<@&") and query.endswith(">") else query
        if role_id.isascii() and role_id.isdecimal() and len(role_id) <= 20:
            found = guild.get_role(int(role_id))
            if found is not None:
                return found, None
        matches = [r for r in guild.roles if query.casefold() in r.name.casefold()]
        exact = [r for r in matches if r.name.casefold() == query.casefold()]
        matches = exact or matches
        if len(matches) == 1:
            return matches[0], None
        if not matches:
            return None, "No role matches that name."
        return None, "Multiple roles match. Choose the intended role from autocomplete."


    @discord.app_commands.command(
        name="role",
        description="Give or remove a user's role (search by partial name)"
    )
    @discord.app_commands.guild_only()
    @discord.app_commands.default_permissions(manage_roles=True)
    @discord.app_commands.describe(user="Member to update", role="Type part of the role name")
    async def role(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        role: str
    ):
        guild = interaction.guild
        moderator = interaction.user
        if guild is None or not isinstance(moderator, discord.Member):
            await interaction.response.send_message(embed=error("Server only."), ephemeral=True)
            return
        if not moderator.guild_permissions.manage_roles:
            await interaction.response.send_message(
                embed=error("You need the Manage Roles permission."), ephemeral=True
            )
            return
        if guild.me is None or not guild.me.guild_permissions.manage_roles:
            await interaction.response.send_message(
                embed=error("I need the Manage Roles permission."), ephemeral=True
            )
            return

        allowed, msg = can_target(moderator, user)
        if not allowed:
            await interaction.response.send_message(embed=error(msg), ephemeral=True)
            return

        selected_role, msg = self.resolve_role(guild, role)
        if msg is None:
            msg = self.role_error(guild, moderator, selected_role)
        if msg:
            await interaction.response.send_message(embed=error(msg), ephemeral=True)
            return

        removing = selected_role in user.roles
        action = "Removed" if removing else "Added"
        reason = f"Rockstar /role: {action} by {moderator} ({moderator.id})"
        try:
            if removing:
                await user.remove_roles(selected_role, reason=reason)
            else:
                await user.add_roles(selected_role, reason=reason)
        except discord.Forbidden:
            await interaction.response.send_message(
                embed=error("Discord denied the role change. Check permissions and role order."),
                ephemeral=True
            )
            return
        except discord.HTTPException:
            await interaction.response.send_message(
                embed=error("Discord could not update the role. Please try again."),
                ephemeral=True
            )
            return

        logging.getLogger(__name__).info(
            "/role guild=%s moderator=%s target=%s action=%s role=%s",
            guild.id, moderator.id, user.id, action, selected_role.id
        )
        description = (
            f"{action} {selected_role.mention} {'from' if removing else 'to'} "
            f"{user.mention}."
        )
        await interaction.response.send_message(
            embed=create_embed("Role Updated", description),
            allowed_mentions=discord.AllowedMentions.none()
        )


    @role.autocomplete("role")
    async def role_autocomplete(self, interaction: discord.Interaction, current: str):
        guild = interaction.guild
        moderator = interaction.user
        if guild is None or not isinstance(moderator, discord.Member):
            return []
        query = current.strip().casefold()
        matches = [
            role for role in guild.roles
            if (query in role.name.casefold() or query == str(role.id))
            and self.role_error(guild, moderator, role) is None
        ]
        matches.sort(key=lambda role: (
            role.name.casefold() != query,
            not role.name.casefold().startswith(query),
            role.name.casefold(),
            role.id
        ))
        return [
            discord.app_commands.Choice(
                name=f"{role.name[:76]} ({role.id})",
                value=str(role.id)
            )
            for role in matches[:25]
        ]


    @discord.app_commands.command(
        name="purge",
        description="Delete messages"
    )
    @commands.has_permissions(manage_messages=True)
    async def purge(
        self,
        interaction,
        amount: int
    ):

        await interaction.response.defer(
            ephemeral=True
        )

        deleted = await interaction.channel.purge(
            limit=amount
        )

        await interaction.followup.send(
            embed=success(
                f"Deleted {len(deleted)} messages."
            )
        )



    @discord.app_commands.command(
        name="mute",
        description="Timeout a user"
    )
    @commands.has_permissions(moderate_members=True)
    async def mute(
        self,
        interaction,
        user: discord.Member,
        minutes: int
    ):

        allowed, msg = can_target(
            interaction.user,
            user
        )

        if not allowed:

            await interaction.response.send_message(
                embed=error(msg),
                ephemeral=True
            )

            return


        await user.timeout(
            timedelta(minutes=minutes)
        )


        await interaction.response.send_message(
            embed=success(
                f"{user.mention} muted for {minutes} minutes."
            )
        )



    @discord.app_commands.command(
        name="unmute",
        description="Remove timeout"
    )
    @commands.has_permissions(moderate_members=True)
    async def unmute(
        self,
        interaction,
        user: discord.Member
    ):

        allowed, msg = can_target(
            interaction.user,
            user
        )

        if not allowed:

            await interaction.response.send_message(
                embed=error(msg),
                ephemeral=True
            )

            return


        await user.timeout(None)


        await interaction.response.send_message(
            embed=success(
                f"{user.mention} unmuted."
            )
        )



    @discord.app_commands.command(
        name="kick",
        description="Kick a user"
    )
    @commands.has_permissions(kick_members=True)
    async def kick(
        self,
        interaction,
        user: discord.Member
    ):

        allowed, msg = can_target(
            interaction.user,
            user
        )

        if not allowed:

            await interaction.response.send_message(
                embed=error(msg),
                ephemeral=True
            )

            return


        await user.kick()


        await interaction.response.send_message(
            embed=success(
                f"{user.mention} kicked."
            )
        )



    @discord.app_commands.command(
        name="ban",
        description="Ban a user"
    )
    @commands.has_permissions(ban_members=True)
    async def ban(
        self,
        interaction,
        user: discord.Member
    ):

        allowed, msg = can_target(
            interaction.user,
            user
        )

        if not allowed:

            await interaction.response.send_message(
                embed=error(msg),
                ephemeral=True
            )

            return


        await user.ban()


        await interaction.response.send_message(
            embed=success(
                f"{user.mention} banned."
            )
        )



    @discord.app_commands.command(
        name="unban",
        description="Unban using ID"
    )
    @commands.has_permissions(ban_members=True)
    async def unban(
        self,
        interaction,
        user_id: str
    ):

        user = await self.bot.fetch_user(
            int(user_id)
        )

        await interaction.guild.unban(
            user
        )


        await interaction.response.send_message(
            embed=success(
                f"{user} unbanned."
            )
        )



    # ==========================
    # CHANNEL COMMANDS
    # ==========================


    @discord.app_commands.command(
        name="lock",
        description="Lock channel"
    )
    @commands.has_permissions(manage_channels=True)
    async def lock(
        self,
        interaction
    ):

        overwrite = interaction.channel.overwrites_for(
            interaction.guild.default_role
        )

        overwrite.send_messages = False


        await interaction.channel.set_permissions(
            interaction.guild.default_role,
            overwrite=overwrite
        )


        await interaction.response.send_message(
            embed=success(
                "Channel locked."
            )
        )



    @discord.app_commands.command(
        name="unlock",
        description="Unlock channel"
    )
    @commands.has_permissions(manage_channels=True)
    async def unlock(
        self,
        interaction
    ):

        overwrite = interaction.channel.overwrites_for(
            interaction.guild.default_role
        )

        overwrite.send_messages = True


        await interaction.channel.set_permissions(
            interaction.guild.default_role,
            overwrite=overwrite
        )


        await interaction.response.send_message(
            embed=success(
                "Channel unlocked."
            )
        )



    # ==========================
    # CUSTOM EMBED
    # ==========================


    @discord.app_commands.command(
        name="embed",
        description="Send a custom embed"
    )
    @commands.has_permissions(manage_messages=True)
    async def embed_command(
        self,
        interaction,
        channel: discord.TextChannel,
        title: str,
        description: str,
        gif_url: str = None
    ):

        embed = create_embed(
            title,
            description,
            gif=gif_url
        )


        await channel.send(
            embed=embed
        )


        await interaction.response.send_message(
            embed=success(
                "Embed sent."
            ),
            ephemeral=True
        )



    # ==========================
    # RAGEBAIT
    # ==========================


    @discord.app_commands.command(
        name="ragebait",
        description="Silently ragebait a user"
    )
    @commands.has_permissions(moderate_members=True)
    async def ragebait(
        self,
        interaction,
        user: discord.Member
    ):

        allowed, msg = can_target(
            interaction.user,
            user
        )

        if not allowed:

            await interaction.response.send_message(
                embed=error(msg),
                ephemeral=True
            )

            return


        self.ragebait_users.add(
            user.id
        )


        await interaction.response.send_message(
            embed=success(
                "Ragebait enabled silently."
            ),
            ephemeral=True
        )


        while user.id in self.ragebait_users:

            try:

                await user.timeout(
                    timedelta(seconds=5)
                )

                await asyncio.sleep(5)

                await user.timeout(None)

                await asyncio.sleep(5)


            except:

                break



    @discord.app_commands.command(
        name="unragebait",
        description="Disable ragebait"
    )
    async def unragebait(
        self,
        interaction,
        user: discord.Member
    ):

        self.ragebait_users.discard(
            user.id
        )


        await user.timeout(None)


        await interaction.response.send_message(
            embed=success(
                "Ragebait disabled."
            ),
            ephemeral=True
        )



    # ==========================
    # INFO COMMANDS
    # ==========================


    @discord.app_commands.command(
        name="channels",
        description="List channels and IDs"
    )
    async def channels(
        self,
        interaction
    ):

        text = ""

        for channel in interaction.guild.channels:

            text += (
                f"{channel.mention} "
                f"`{channel.id}`\n"
            )


        await interaction.response.send_message(
            embed=create_embed(
                "Channels",
                text[:4000]
            )
        )



    @discord.app_commands.command(
        name="snipe",
        description="Show deleted message"
    )
    async def snipe(
        self,
        interaction
    ):

        message = self.deleted_messages.get(
            interaction.channel.id
        )

        if not message:

            await interaction.response.send_message(
                embed=error(
                    "Nothing to snipe."
                ),
                ephemeral=True
            )

            return


        await interaction.response.send_message(
            embed=create_embed(
                "Deleted Message",
                f"{message.author.mention}\n\n{message.content}"
            )
        )



    @discord.app_commands.command(
        name="editsnipe",
        description="Show edited message"
    )
    async def editsnipe(
        self,
        interaction
    ):

        data = self.edited_messages.get(
            interaction.channel.id
        )

        if not data:

            await interaction.response.send_message(
                embed=error(
                    "Nothing to editsnipe."
                ),
                ephemeral=True
            )

            return


        before, after = data


        await interaction.response.send_message(
            embed=create_embed(
                "Edited Message",
                (
                    f"Before:\n{before.content}\n\n"
                    f"After:\n{after.content}"
                )
            )
        )



async def setup(bot):
    await bot.add_cog(
        Moderation(bot)
    )