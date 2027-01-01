import discord
from discord.ext import commands
import asyncio
import logging
import random
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, replace
from datetime import timedelta

from utils.embeds import section_helpers
create_embed, success, error, info = section_helpers("Security")
from utils.permissions import can_target
from utils.protection import dangerous
from config import OWNER_ID, TEST_GUILD_ID


_BLOCKED_PHRASES = re.compile(r"\b(?:lily|at\s+ease)\b", re.IGNORECASE)


@dataclass(frozen=True)
class RagebaitSession:
    moderator_id: int
    original_nick: str | None
    scrambled_nick: str
    active: bool


class Moderation(commands.Cog):

    def __init__(self, bot):
        self.bot=bot
        self.ragebait_tasks={}
        self.ragebait_sessions={}
        self.ragebait_guard=asyncio.Lock()
        self.skull_sessions={}
        self.skull_guard=asyncio.Lock()
        self.skull_registration_guard=asyncio.Lock()
        self.skull_registered=set()
        self.deleted_messages=OrderedDict()
        self.edited_messages=OrderedDict()
        self.channel_lock=asyncio.Lock()
        self.voice_lock_guard=asyncio.Lock()
        self.voice_locks={}
        self.voice_grandfathered={}
        self.voice_sweep_task=None
        self.jail_guard=asyncio.Lock()

    async def cog_load(self):
        economy=self.bot.get_cog("Economy")
        async with economy.db.pool.acquire() as c:
            await c.execute("""CREATE TABLE IF NOT EXISTS rc_autoroles (
                guild_id BIGINT PRIMARY KEY,role_id BIGINT NOT NULL);
                CREATE TABLE IF NOT EXISTS rc_channel_locks (
                    guild_id BIGINT NOT NULL,channel_id BIGINT NOT NULL,
                    previous_send BOOLEAN,active BOOLEAN NOT NULL DEFAULT TRUE,
                    PRIMARY KEY(guild_id,channel_id)
                );
                ALTER TABLE rc_channel_locks ADD COLUMN IF NOT EXISTS active BOOLEAN NOT NULL DEFAULT TRUE;
                CREATE TABLE IF NOT EXISTS rc_voice_locks (
                    guild_id BIGINT NOT NULL,
                    channel_id BIGINT NOT NULL,
                    allowed_ids BIGINT[] NOT NULL,
                    grandfathered_ids BIGINT[] NOT NULL DEFAULT ARRAY[]::BIGINT[],
                    PRIMARY KEY(guild_id,channel_id)
                );
                ALTER TABLE rc_voice_locks ADD COLUMN IF NOT EXISTS
                    grandfathered_ids BIGINT[] NOT NULL DEFAULT ARRAY[]::BIGINT[]""")
            rows=await c.fetch("SELECT guild_id,channel_id,allowed_ids,grandfathered_ids FROM rc_voice_locks")
            self.voice_locks={(row["guild_id"],row["channel_id"]):set(row["allowed_ids"]) for row in rows}
            self.voice_grandfathered={(row["guild_id"],row["channel_id"]):set(row["grandfathered_ids"]) for row in rows}
            await c.execute("""CREATE TABLE IF NOT EXISTS rc_jail_config (
                guild_id BIGINT PRIMARY KEY,channel_id BIGINT NOT NULL,role_id BIGINT NOT NULL);
                CREATE TABLE IF NOT EXISTS rc_jail_members (
                    guild_id BIGINT NOT NULL,member_id BIGINT NOT NULL,
                    channel_id BIGINT NOT NULL,role_id BIGINT NOT NULL,
                    reason TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'active',
                    PRIMARY KEY(guild_id,member_id));
                CREATE TABLE IF NOT EXISTS rc_jail_overwrites (
                    guild_id BIGINT NOT NULL,member_id BIGINT NOT NULL,channel_id BIGINT NOT NULL,
                    previous_view BOOLEAN,previous_send BOOLEAN,previous_history BOOLEAN,
                    previous_connect BOOLEAN,
                    PRIMARY KEY(guild_id,member_id,channel_id))""")
            await c.execute("""CREATE TABLE IF NOT EXISTS rc_ragebait (
                guild_id BIGINT NOT NULL,member_id BIGINT NOT NULL,
                moderator_id BIGINT NOT NULL,original_nick TEXT,
                scrambled_nick TEXT NOT NULL,active BOOLEAN NOT NULL DEFAULT FALSE,
                PRIMARY KEY(guild_id,member_id))""")
            rows=await c.fetch("SELECT * FROM rc_ragebait")
            self.ragebait_sessions={(row["guild_id"],row["member_id"]):RagebaitSession(
                row["moderator_id"],row["original_nick"],row["scrambled_nick"],row["active"])
                for row in rows}
            await c.execute("""CREATE TABLE IF NOT EXISTS rc_skull_sessions (
                guild_id BIGINT NOT NULL,member_id BIGINT NOT NULL,
                moderator_id BIGINT NOT NULL,
                PRIMARY KEY(guild_id,member_id))""")
            rows=await c.fetch("SELECT guild_id,member_id,moderator_id FROM rc_skull_sessions")
            self.skull_sessions={(row["guild_id"],row["member_id"]):row["moderator_id"] for row in rows}
        self.voice_sweep_task=asyncio.create_task(self.voice_sweep_loop())

    @commands.Cog.listener()
    async def on_guild_channel_delete(self,channel):
        economy=self.bot.get_cog("Economy")
        if economy is not None and economy.db.pool is not None:
            async with economy.db.pool.acquire() as c:
                await c.execute("DELETE FROM rc_channel_locks WHERE guild_id=$1 AND channel_id=$2",channel.guild.id,channel.id)

        key=(channel.guild.id,channel.id)
        async with self.voice_lock_guard:
            if key in self.voice_locks:
                async with self.bot.get_cog("Economy").db.pool.acquire() as c:
                    await c.execute("DELETE FROM rc_voice_locks WHERE guild_id=$1 AND channel_id=$2",*key)
                self.voice_locks.pop(key,None)
                self.voice_grandfathered.pop(key,None)

    def cog_unload(self):
        if self.voice_sweep_task is not None:
            self.voice_sweep_task.cancel()
        for task in self.ragebait_tasks.values():
            task.cancel()
        self.ragebait_tasks.clear()

    def remember(self, cache, key, value):
        # Limit transient snipe storage to recent messages and bounded size.
        now=time.monotonic()
        while cache and next(iter(cache.values()))[0]+900<=now:
            cache.popitem(last=False)
        cache[key]=(now,value)
        cache.move_to_end(key)
        while len(cache)>1000:
            cache.popitem(last=False)

    def recall(self, cache, key):
        entry=cache.get(key)
        if entry is None:
            return None
        if time.monotonic()-entry[0]>=900:
            cache.pop(key,None)
            return None
        return entry[1]

    @staticmethod
    def blocked_phrase(content):
        return bool(_BLOCKED_PHRASES.search(content or ""))

    async def delete_blocked_message(self, message):
        try:
            await message.delete()
        except discord.NotFound:
            # Another moderator or listener already deleted it.
            pass
        except discord.HTTPException:
            logging.getLogger(__name__).warning(
                "Automatic message filter could not delete message %s in guild %s",
                message.id, message.guild.id
            )

    @commands.Cog.listener()
    async def on_message_delete(self,message):
        if message.guild is None or message.author.bot or self.blocked_phrase(message.content):
            return
        self.remember(self.deleted_messages,(message.guild.id,message.channel.id),(message.author.id,message.content))

    @commands.Cog.listener()
    async def on_message_edit(self,before,after):
        if before.guild is None or before.author.bot or before.content==after.content:
            return
        if self.blocked_phrase(after.content):
            await self.delete_blocked_message(after)
            return
        if self.blocked_phrase(before.content):
            return
        self.remember(self.edited_messages,(before.guild.id,before.channel.id),(before.content,after.content))

    @commands.Cog.listener()
    async def on_message(self,message):
        if message.guild is None or message.author.bot:
            return
        if self.blocked_phrase(message.content):
            await self.delete_blocked_message(message)
            return
        await self.react_skull(message)
        session=self.ragebait_sessions.get((message.guild.id,message.author.id))
        if session is None or not session.active:
            return
        moderator=message.guild.get_member(session.moderator_id)
        member=message.guild.get_member(message.author.id)
        if self.ragebait_permission_error(moderator,member):
            return
        if not (message.channel.permissions_for(moderator).manage_messages
                and message.channel.permissions_for(message.guild.me).manage_messages):
            return
        try:
            await message.delete()
        except discord.NotFound:
            pass
        except discord.HTTPException:
            logging.getLogger(__name__).warning("Ragebait message deletion refused in guild %s",message.guild.id)

    @staticmethod
    def skull_permission_error(moderator,member):
        if moderator is None or member is None or member.guild.me is None:
            return "The member, moderator or bot is unavailable."
        if not moderator.guild_permissions.manage_messages:
            return "You need Manage Messages to use this command."
        if member.bot or member.guild_permissions.administrator:
            return "This action cannot target a bot or administrator."
        allowed,msg=can_target(moderator,member)
        return None if allowed else msg

    async def react_skull(self,message):
        key=(message.guild.id,message.author.id)
        moderator_id=self.skull_sessions.get(key)
        if moderator_id is None:
            return
        moderator=message.guild.get_member(moderator_id)
        if self.skull_permission_error(moderator,message.author):
            return
        if not message.channel.permissions_for(moderator).manage_messages:
            return
        permissions=message.channel.permissions_for(message.guild.me)
        if not (permissions.view_channel and permissions.read_message_history and permissions.add_reactions):
            return
        if self.skull_sessions.get(key)!=moderator_id:
            return
        try:
            await message.add_reaction("💀")
        except discord.HTTPException:
            # Deleted messages or channels with changed permissions must not break the listener.
            pass

    @discord.app_commands.guild_only()
    @discord.app_commands.default_permissions(manage_messages=True)
    async def skull(self,interaction: discord.Interaction,user: discord.Member):
        failure=self.skull_permission_error(interaction.user,user)
        if failure:
            await interaction.response.send_message(embed=error(failure),ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        key=(interaction.guild_id,user.id)
        async with self.skull_guard:
            async with self.bot.get_cog("Economy").db.pool.acquire() as c:
                await c.execute("""INSERT INTO rc_skull_sessions (guild_id,member_id,moderator_id)
                    VALUES ($1,$2,$3) ON CONFLICT (guild_id,member_id)
                    DO UPDATE SET moderator_id=EXCLUDED.moderator_id""",*key,interaction.user.id)
            self.skull_sessions[key]=interaction.user.id
        await interaction.followup.send(embed=success(f"💀 Auto-reactions enabled for {user.mention}. Use /skullstop to stop."),ephemeral=True)

    @discord.app_commands.guild_only()
    @discord.app_commands.default_permissions(manage_messages=True)
    async def skullstop(self,interaction: discord.Interaction,user: discord.Member | None=None):
        if not interaction.user.guild_permissions.manage_messages:
            await interaction.response.send_message(embed=error("You need Manage Messages to use this command."),ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        guild_id=interaction.guild_id
        async with self.skull_guard:
            async with self.bot.get_cog("Economy").db.pool.acquire() as c:
                if user is not None:
                    await c.execute("DELETE FROM rc_skull_sessions WHERE guild_id=$1 AND member_id=$2",guild_id,user.id)
                else:
                    await c.execute("DELETE FROM rc_skull_sessions WHERE guild_id=$1",guild_id)
            keys=[key for key in self.skull_sessions if key[0]==guild_id and (user is None or key[1]==user.id)]
            for key in keys:
                self.skull_sessions.pop(key,None)
        if not keys:
            message="No matching skull auto-reactions were active."
        elif user is None:
            message=f"💀 Stopped skull auto-reactions for {len(keys)} member(s) in this server."
        else:
            message=f"💀 Stopped skull auto-reactions for {user.mention}."
        await interaction.followup.send(embed=success(message),ephemeral=True)

    async def register_skull_commands(self,guild):
        # Discord limits global slash commands to 100. These two are guild-local.
        # Staging copies its full global catalog into one guild.
        if TEST_GUILD_ID is not None:
            return
        async with self.skull_registration_guard:
            if guild.id in self.skull_registered:
                return
            for name,description,callback in (
                ("skull","Automatically react with a skull to a member's new messages",self.skull),
                ("skullstop","Stop skull reactions for a member, or everyone in this server",self.skullstop),
            ):
                command=discord.app_commands.Command(name=name,description=description,callback=callback)
                self.bot.tree.add_command(command,guild=guild,override=True)
            try:
                await self.bot.tree.sync(guild=guild)
            except discord.HTTPException:
                logging.getLogger(__name__).warning("Skull command sync failed in guild %s",guild.id)
                return
            self.skull_registered.add(guild.id)
            print(f"Registered skull commands in guild {guild.id}")

    @commands.Cog.listener()
    async def on_guild_join(self,guild):
        await self.register_skull_commands(guild)

    @staticmethod
    def assignable_role(guild,role):
        if role is None or guild.me is None or not guild.me.guild_permissions.manage_roles:
            return False
        if role.is_default() or role.managed or role>=guild.me.top_role:
            return False
        return not any(getattr(role.permissions,key,False) for key in
                       ("administrator","manage_roles","manage_guild","ban_members","kick_members","moderate_members","manage_channels","manage_webhooks"))

    @commands.Cog.listener()
    async def on_member_join(self,member):
        try:
            economy=self.bot.get_cog("Economy")
            async with economy.db.pool.acquire() as c:
                role_id=await c.fetchval("SELECT role_id FROM rc_autoroles WHERE guild_id=$1",member.guild.id)
            role=member.guild.get_role(role_id) if role_id else None
            if self.assignable_role(member.guild,role):
                await member.add_roles(role,reason="Rockstar autorole")
        except Exception:
            logging.getLogger(__name__).exception("Autorole assignment failed")
        try:
            await self.reapply_jail_on_join(member)
        except Exception:
            logging.getLogger(__name__).exception("Jail rejoin enforcement failed")

    @discord.app_commands.guild_only()
    @discord.app_commands.command(name="autorole",description="Set the automatic join role")
    @discord.app_commands.checks.has_permissions(manage_roles=True)
    async def autorole(self,interaction,role:discord.Role):
        if not self.assignable_role(interaction.guild,role) or (interaction.user.id!=interaction.guild.owner_id and role>=interaction.user.top_role):
            await interaction.response.send_message(embed=error("This role cannot be assigned automatically."),ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        async with self.bot.get_cog("Economy").db.pool.acquire() as c:
            await c.execute("""INSERT INTO rc_autoroles VALUES($1,$2)
                ON CONFLICT(guild_id) DO UPDATE SET role_id=EXCLUDED.role_id""",interaction.guild_id,role.id)
        await interaction.followup.send(embed=success(f"Autorole set to {role.mention}."),ephemeral=True)

    @discord.app_commands.guild_only()
    @discord.app_commands.command(name="removeautorole",description="Remove automatic role")
    @discord.app_commands.checks.has_permissions(manage_roles=True)
    async def removeautorole(self,interaction):
        await interaction.response.defer(ephemeral=True)
        async with self.bot.get_cog("Economy").db.pool.acquire() as c:
            await c.execute("DELETE FROM rc_autoroles WHERE guild_id=$1",interaction.guild_id)
        await interaction.followup.send(embed=success("Autorole removed."),ephemeral=True)


    # ==========================
    # MODERATION
    # ==========================


    def report_protected_action(self, interaction, action):
        if callable(getattr(self.bot, "dispatch", None)) and self.bot.get_cog("Protection") is not None:
            self.bot.dispatch("rockstar_protected_action", interaction.guild, interaction.user.id,
                              interaction.id, action)

    @staticmethod
    def role_error(guild, moderator, role, *, removing=False):
        if role.is_default() or role.managed:
            return f"That role cannot be {'removed' if removing else 'assigned'} manually."
        if not moderator.guild_permissions.manage_roles:
            return "You need the Manage Roles permission."
        me = guild.me
        if me is None or not me.guild_permissions.manage_roles:
            return "I need the Manage Roles permission."
        if role >= me.top_role:
            return "That role is equal to or higher than my highest role."
        if (removing or moderator.id != guild.owner_id) and role >= moderator.top_role:
            return "That role is equal to or higher than your highest role."
        if (not removing and not moderator.guild_permissions.administrator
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
        await self.change_member_role(interaction, user, role)

    @discord.app_commands.command(
        name="removerole",
        description="Remove a role from a lower-ranked member (search by partial name)"
    )
    @discord.app_commands.guild_only()
    @discord.app_commands.default_permissions(manage_roles=True)
    @discord.app_commands.describe(user="Lower-ranked member to update", role="Type part of the role name")
    async def removerole(self, interaction: discord.Interaction, user: discord.Member, role: str):
        await self.change_member_role(interaction, user, role, remove_only=True)

    async def change_member_role(self, interaction, user, role, *, remove_only=False):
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
            msg = self.role_error(guild, moderator, selected_role, removing=remove_only)
        if msg:
            await interaction.response.send_message(embed=error(msg), ephemeral=True)
            return

        removing = selected_role in user.roles
        if remove_only and not removing:
            await interaction.response.send_message(
                embed=error("That member does not have the selected role."), ephemeral=True
            )
            return
        command_name = "/removerole" if remove_only else "/role"
        action = "Removed" if removing else "Added"
        reason = f"Rockstar {command_name}: {action} by {moderator} ({moderator.id})"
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

        if dangerous(selected_role.permissions):
            self.report_protected_action(interaction, f"Rockstar {command_name}")
        logging.getLogger(__name__).info(
            "%s guild=%s moderator=%s target=%s action=%s role=%s",
            command_name, guild.id, moderator.id, user.id, action, selected_role.id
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
        return self.role_choices(interaction, current)

    @removerole.autocomplete("role")
    async def removerole_autocomplete(self, interaction: discord.Interaction, current: str):
        return self.role_choices(interaction, current, removing=True)

    def role_choices(self, interaction, current, *, removing=False):
        guild = interaction.guild
        moderator = interaction.user
        if guild is None or not isinstance(moderator, discord.Member):
            return []
        query = current.strip().casefold()
        matches = [
            role for role in guild.roles
            if (query in role.name.casefold() or query == str(role.id))
            and self.role_error(guild, moderator, role, removing=removing) is None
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


    @discord.app_commands.guild_only()
    @discord.app_commands.command(
        name="purge",
        description="Delete messages"
    )
    @discord.app_commands.checks.has_permissions(manage_messages=True)
    async def purge(
        self,
        interaction,
        amount: int
    ):

        if not 1 <= amount <= 100:
            await interaction.response.send_message(embed=error("Amount must be 1–100."), ephemeral=True)
            return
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



    @discord.app_commands.guild_only()
    @discord.app_commands.command(
        name="mute",
        description="Timeout a user"
    )
    @discord.app_commands.checks.has_permissions(moderate_members=True)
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


        if not 1 <= minutes <= 40320:
            await interaction.response.send_message(embed=error("Minutes must be 1–40320."), ephemeral=True)
            return
        await user.timeout(
            timedelta(minutes=minutes)
        )


        await interaction.response.send_message(
            embed=success(
                f"{user.mention} muted for {minutes} minutes."
            )
        )



    @discord.app_commands.guild_only()
    @discord.app_commands.command(
        name="unmute",
        description="Remove timeout"
    )
    @discord.app_commands.checks.has_permissions(moderate_members=True)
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



    @discord.app_commands.guild_only()
    @discord.app_commands.command(
        name="kick",
        description="Kick a user"
    )
    @discord.app_commands.checks.has_permissions(kick_members=True)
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
        self.report_protected_action(interaction, "Rockstar /kick")


        await interaction.response.send_message(
            embed=success(
                f"{user.mention} kicked."
            )
        )



    @discord.app_commands.guild_only()
    @discord.app_commands.command(
        name="ban",
        description="Ban a user and notify them of the reason"
    )
    @discord.app_commands.describe(user="Member to ban", reason="Reason for the ban")
    @discord.app_commands.checks.has_permissions(ban_members=True)
    async def ban(
        self,
        interaction,
        user: discord.Member,
        reason: str
    ):
        allowed, msg = can_target(interaction.user, user)
        if not allowed:
            await interaction.response.send_message(embed=error(msg), ephemeral=True)
            return

        reason = reason.strip()
        if not reason or len(reason) > 512:
            await interaction.response.send_message(
                embed=error("Provide a ban reason between 1 and 512 characters."),
                ephemeral=True
            )
            return

        if not interaction.guild.me.guild_permissions.ban_members:
            await interaction.response.send_message(
                embed=error("I do not have permission to ban members."),
                ephemeral=True
            )
            return

        await interaction.response.defer()

        # Notify before removing the shared server, which may prevent further DMs.
        notice = None
        try:
            notice = await asyncio.wait_for(
                user.send(
                    f"You were banned for: {reason}\nServer: {interaction.guild.name}",
                    allowed_mentions=discord.AllowedMentions.none()
                ),
                timeout=8
            )
        except (discord.HTTPException, asyncio.TimeoutError):
            pass

        try:
            await user.ban(reason=reason, delete_message_seconds=0)
        except discord.HTTPException:
            if notice is not None:
                try:
                    await notice.edit(
                        content=f"Correction: The ban from {interaction.guild.name} could not be completed.",
                        allowed_mentions=discord.AllowedMentions.none()
                    )
                except discord.HTTPException:
                    logging.getLogger(__name__).warning("Could not correct failed ban notice for %s", user.id)
            await interaction.followup.send(
                embed=error("Discord could not ban this member. Check my permissions and role position."),
                ephemeral=True
            )
            return

        self.report_protected_action(interaction, "Rockstar /ban")
        dm_status = "Ban reason sent by DM." if notice is not None else "Could not confirm delivery of the ban reason by DM."
        await interaction.followup.send(
            embed=success(f"{user.mention} banned.\n{dm_status}"),
            allowed_mentions=discord.AllowedMentions.none()
        )


    @discord.app_commands.guild_only()
    @discord.app_commands.command(
        name="unban",
        description="Unban using ID"
    )
    @discord.app_commands.checks.has_permissions(ban_members=True)
    async def unban(
        self,
        interaction,
        user_id: str
    ):

        if not user_id.isascii() or not user_id.isdecimal() or len(user_id)>19 or not 0<int(user_id)<2**63:
            await interaction.response.send_message(embed=error("Invalid Discord user ID."),ephemeral=True)
            return
        user = discord.Object(id=int(user_id))
        await interaction.guild.unban(user)


        await interaction.response.send_message(
            embed=success(
                f"User {user_id} unbanned."
            )
        )



    # ==========================
    # CHANNEL COMMANDS
    # ==========================


    async def set_channel_lock(self, interaction, locked):
        channel=interaction.channel
        if not callable(getattr(channel,"overwrites_for",None)) or not callable(getattr(channel,"set_permissions",None)):
            await interaction.response.send_message(embed=error("This channel type cannot be locked with this command."),ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        guild=interaction.guild
        pool=self.bot.get_cog("Economy").db.pool
        async with self.channel_lock:
            overwrite=channel.overwrites_for(guild.default_role)
            async with pool.acquire() as c:
                if locked:
                    # Save the original tri-state permission before the Discord edit.
                    # Repeat /lock calls cannot overwrite it.
                    await c.execute("""INSERT INTO rc_channel_locks(guild_id,channel_id,previous_send)
                        VALUES($1,$2,$3) ON CONFLICT(guild_id,channel_id) DO UPDATE
                        SET previous_send=EXCLUDED.previous_send,active=TRUE
                        WHERE NOT rc_channel_locks.active""",guild.id,channel.id,overwrite.send_messages)
                    overwrite.send_messages=False
                else:
                    row=await c.fetchrow("SELECT previous_send,active FROM rc_channel_locks WHERE guild_id=$1 AND channel_id=$2",guild.id,channel.id)
                    if row is not None and not row["active"]:
                        await interaction.followup.send(embed=success("Rockstar has already restored this channel."),ephemeral=True)
                        return
                    # Older Rockstar builds saved no snapshot. Preserve their
                    # explicit unlock behavior if a channel has no saved state.
                    overwrite.send_messages=row["previous_send"] if row is not None else True
            try:
                await channel.set_permissions(
                    guild.default_role,overwrite=None if overwrite.is_empty() else overwrite,
                    reason="Rockstar channel lock" if locked else "Rockstar channel unlock"
                )
            except discord.HTTPException:
                await interaction.followup.send(embed=error("Discord could not update this channel. The saved permission state is retained for retry."),ephemeral=True)
                return
            if locked:
                self.report_protected_action(interaction, "Rockstar /lock")
            if not locked:
                async with pool.acquire() as c:
                    await c.execute("UPDATE rc_channel_locks SET active=FALSE WHERE guild_id=$1 AND channel_id=$2",guild.id,channel.id)
            message="Channel locked." if locked else (
                "Original channel permission restored (previously denied)." if overwrite.send_messages is False
                else "Channel unlocked. Original permission restored." if row is not None
                else "Channel unlocked."
            )
        await interaction.followup.send(embed=success(message),ephemeral=True)

    @discord.app_commands.guild_only()
    @discord.app_commands.command(name="lock",description="Lock channel")
    @discord.app_commands.checks.has_permissions(manage_channels=True)
    async def lock(self,interaction):
        await self.set_channel_lock(interaction,True)

    @discord.app_commands.guild_only()
    @discord.app_commands.command(name="unlock",description="Unlock channel")
    @discord.app_commands.checks.has_permissions(manage_channels=True)
    async def unlock(self,interaction):
        await self.set_channel_lock(interaction,False)


    # ==========================
    # CUSTOM EMBED
    # ==========================


    @discord.app_commands.guild_only()
    @discord.app_commands.command(
        name="embed",
        description="Send a custom embed"
    )
    @discord.app_commands.checks.has_permissions(manage_messages=True)
    async def embed_command(
        self,
        interaction,
        channel: discord.TextChannel,
        title: str,
        description: str,
        gif_url: str = None
    ):

        perms=channel.permissions_for(interaction.user)
        if not (perms.view_channel and perms.send_messages and perms.manage_messages):
            await interaction.response.send_message(embed=error("You cannot send embeds to that channel."),ephemeral=True)
            return
        if len(title)>220 or len(description)>4096:
            await interaction.response.send_message(embed=error("Title or description is too long."),ephemeral=True)
            return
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


    @staticmethod
    def scramble_nickname(name):
        # Use visible keyboard spam instead of rearranging the member's name.
        rng=random.SystemRandom()
        scrambled="".join(rng.choices("asdfghjkl",k=14))
        if scrambled==name.strip().casefold():
            scrambled=("s" if scrambled[0]=="a" else "a")+scrambled[1:]
        return scrambled

    @staticmethod
    async def verified_ragebait_nickname(member,nickname,reason):
        """Check the persisted guild nickname, not the slash command's cached Member."""
        try:
            await member.edit(nick=nickname,reason=reason)
            updated=await member.guild.fetch_member(member.id)
        except discord.HTTPException as exc:
            logging.getLogger(__name__).warning("Ragebait nickname update/verification failed in guild %s: HTTP %s (Discord %s)",
                                              member.guild.id,exc.status,exc.code)
            return f"Discord could not change or verify the server nickname (HTTP {exc.status}, code {exc.code}). Check Manage Nicknames and role hierarchy."
        if updated.nick!=nickname:
            logging.getLogger(__name__).warning("Ragebait nickname verification mismatch in guild %s",member.guild.id)
            return "Discord did not retain the requested server nickname. Another nickname change may have occurred."
        return None

    @staticmethod
    def nickname_label(nickname):
        return discord.utils.escape_markdown(discord.utils.escape_mentions(nickname or "No server nickname"))

    @staticmethod
    def ragebait_permission_error(moderator,member):
        if moderator is None or member is None or member.guild.me is None:
            return "The member, moderator or bot is unavailable."
        if member.bot or member.guild_permissions.administrator:
            return "This action cannot target a bot or administrator."
        allowed,msg=can_target(moderator,member)
        if not allowed:
            return msg
        for actor,label in ((moderator,"You"),(member.guild.me,"I")):
            permissions=actor.guild_permissions
            if not (permissions.moderate_members and permissions.manage_messages and permissions.manage_nicknames):
                return f"{label} need Moderate Members, Manage Messages and Manage Nicknames."
        return None

    def launch_ragebait(self,guild,key,session):
        task=self.ragebait_tasks.get(key)
        if task is None or task.done():
            self.ragebait_tasks[key]=asyncio.create_task(self.ragebait_loop(guild,key[1],session.moderator_id))

    @commands.Cog.listener()
    async def on_ready(self):
        for guild in self.bot.guilds:
            await self.register_skull_commands(guild)
        # Saved sessions survive a bot restart; restart only their timeout tasks.
        for key,session in list(self.ragebait_sessions.items()):
            guild=self.bot.get_guild(key[0])
            if guild is not None and session.active:
                self.launch_ragebait(guild,key,session)

    async def ragebait_loop(self,guild,user_id,moderator_id):
        key=(guild.id,user_id)
        try:
            while True:
                session=self.ragebait_sessions.get(key)
                if session is None or not session.active:
                    return
                member=guild.get_member(user_id)
                moderator=guild.get_member(moderator_id)
                if self.ragebait_permission_error(moderator,member):
                    return
                # Never clear or shorten an independently applied normal mute.
                if not member.is_timed_out():
                    await member.timeout(timedelta(seconds=5),reason="Rockstar ragebait")
                await asyncio.sleep(10)
        except discord.HTTPException:
            # A failed timeout must not discard the saved session or nickname backup.
            logging.getLogger(__name__).warning("Ragebait timeout task stopped: Discord refused timeout")
        finally:
            if self.ragebait_tasks.get(key) is asyncio.current_task():
                self.ragebait_tasks.pop(key,None)

    @discord.app_commands.guild_only()
    @discord.app_commands.command(name="ragebait",description="Apply temporary message, timeout and nickname moderation")
    @discord.app_commands.checks.has_permissions(moderate_members=True,manage_messages=True,manage_nicknames=True)
    async def ragebait(self,interaction,user:discord.Member):
        msg=self.ragebait_permission_error(interaction.user,user)
        if msg:
            await interaction.response.send_message(embed=error(msg),ephemeral=True)
            return
        key=(interaction.guild_id,user.id)
        await interaction.response.defer(ephemeral=True)
        async with self.ragebait_guard:
            try:
                user=await interaction.guild.fetch_member(user.id)
            except discord.HTTPException:
                await interaction.followup.send(embed=error("I couldn't retrieve the member's current server nickname from Discord."),ephemeral=True)
                return
            msg=self.ragebait_permission_error(interaction.user,user)
            if msg:
                await interaction.followup.send(embed=error(msg),ephemeral=True)
                return
            saved=self.ragebait_sessions.get(key)
            if saved is not None:
                if not saved.active:
                    await interaction.followup.send(embed=error("A nickname backup already exists. Use /unragebait first."),ephemeral=True)
                    return
                if user.nick!=saved.scrambled_nick:
                    if user.nick!=saved.original_nick or self.ragebait_permission_error(interaction.guild.get_member(saved.moderator_id),user):
                        await interaction.followup.send(embed=error("The nickname or original moderator's permissions changed. Use /unragebait before starting a new session."),ephemeral=True)
                        return
                    # An explicit repeat command can repair a missing scramble without
                    # overwriting the original nickname backup or another moderator's edit.
                    failure=await self.verified_ragebait_nickname(user,saved.scrambled_nick,f"Rockstar ragebait retry by {interaction.user.id}")
                    if failure:
                        await interaction.followup.send(embed=error(f"Ragebait was already active. {failure}"),ephemeral=True)
                        return
                await interaction.followup.send(embed=success(f"Ragebait is already active. Verified server nickname: **{self.nickname_label(saved.scrambled_nick)}**."),ephemeral=True)
                return
            session=RagebaitSession(interaction.user.id,user.nick,self.scramble_nickname(user.display_name),False)
            pool=self.bot.get_cog("Economy").db.pool
            async with pool.acquire() as c:
                # Save the original nickname before changing Discord, including NULL.
                await c.execute("INSERT INTO rc_ragebait VALUES($1,$2,$3,$4,$5,FALSE)",
                                *key,session.moderator_id,session.original_nick,session.scrambled_nick)
            self.ragebait_sessions[key]=session
            failure=await self.verified_ragebait_nickname(user,session.scrambled_nick,f"Rockstar ragebait by {interaction.user.id}")
            if failure:
                await interaction.followup.send(embed=error(f"{failure} No active moderation was started; use /unragebait to clear or restore the backup."),ephemeral=True)
                return
            async with pool.acquire() as c:
                await c.execute("UPDATE rc_ragebait SET active=TRUE WHERE guild_id=$1 AND member_id=$2",*key)
            session=replace(session,active=True)
            self.ragebait_sessions[key]=session
            self.launch_ragebait(interaction.guild,key,session)
        await interaction.followup.send(embed=success(f"Ragebait enabled. Verified server nickname: **{self.nickname_label(session.scrambled_nick)}**. New messages will be removed in permitted channels, and brief timeouts continue until /unragebait. Their global username is unchanged."),ephemeral=True)

    @discord.app_commands.guild_only()
    @discord.app_commands.command(name="unragebait",description="Disable ragebait")
    @discord.app_commands.checks.has_permissions(moderate_members=True,manage_messages=True,manage_nicknames=True)
    async def unragebait(self,interaction,user:discord.Member):
        allowed,msg=can_target(interaction.user,user)
        if not allowed:
            await interaction.response.send_message(embed=error(msg),ephemeral=True)
            return
        key=(interaction.guild_id,user.id)
        await interaction.response.defer(ephemeral=True)
        async with self.ragebait_guard:
            session=self.ragebait_sessions.get(key)
            if session is None:
                await interaction.followup.send(embed=error("Ragebait is not active."),ephemeral=True)
                return
            pool=self.bot.get_cog("Economy").db.pool
            async with pool.acquire() as c:
                await c.execute("UPDATE rc_ragebait SET active=FALSE WHERE guild_id=$1 AND member_id=$2",*key)
            self.ragebait_sessions[key]=replace(session,active=False)
            task=self.ragebait_tasks.pop(key,None)
            if task is not None:
                task.cancel()
                await asyncio.gather(task,return_exceptions=True)
            # Preserve unrelated nickname changes made after the original command.
            try:
                user=await interaction.guild.fetch_member(user.id)
            except discord.HTTPException:
                await interaction.followup.send(embed=error("Message deletion and timeout cycling stopped. I couldn't verify the current nickname; the backup is saved. Retry /unragebait."),ephemeral=True)
                return
            if user.nick==session.scrambled_nick:
                allowed,msg=can_target(interaction.user,user)
                failure=msg if not allowed else await self.verified_ragebait_nickname(user,session.original_nick,f"Rockstar unragebait by {interaction.user.id}")
                if failure:
                    await interaction.followup.send(embed=error(f"Message deletion and timeout cycling stopped. {failure} The backup is saved; retry /unragebait after checking permissions."),ephemeral=True)
                    return
                restored="Original server nickname restored."
            elif user.nick==session.original_nick:
                restored="The original server nickname is already in place."
            else:
                restored="The server nickname was already changed, so the newer nickname was left intact."
            async with pool.acquire() as c:
                await c.execute("DELETE FROM rc_ragebait WHERE guild_id=$1 AND member_id=$2",*key)
            self.ragebait_sessions.pop(key,None)
        # The brief timeout expires naturally; do not remove independent mutes.
        await interaction.followup.send(embed=success(f"Ragebait disabled. {restored} Any five-second timeout will expire naturally."),ephemeral=True)


    # ==========================
    # INFO COMMANDS
    # ==========================


    @discord.app_commands.guild_only()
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
            if not channel.permissions_for(interaction.user).view_channel:
                continue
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



    @discord.app_commands.guild_only()
    @discord.app_commands.command(
        name="snipe",
        description="Show deleted message"
    )
    async def snipe(
        self,
        interaction
    ):

        message = self.recall(self.deleted_messages,(interaction.guild_id,interaction.channel.id))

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
                f"<@{message[0]}>\n\n{message[1][:3900] or '(No text content)'}"
            ),allowed_mentions=discord.AllowedMentions.none()
        )



    @discord.app_commands.guild_only()
    @discord.app_commands.command(
        name="editsnipe",
        description="Show edited message"
    )
    async def editsnipe(
        self,
        interaction
    ):

        data = self.recall(self.edited_messages,(interaction.guild_id,interaction.channel.id))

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
                    f"Before:\n{before[:1950]}\n\n"
                    f"After:\n{after[:1950]}"
                )
            ),allowed_mentions=discord.AllowedMentions.none()
        )



    # Voice locks are enforced by disconnecting unauthorized joins rather than
    # changing Connect overwrites, which administrators can bypass.
    async def voice_reply(self, interaction, message, failed=False):
        embed=error(message) if failed else success(message)
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed,ephemeral=True,allowed_mentions=discord.AllowedMentions.none())
        else:
            await interaction.response.send_message(embed=embed,ephemeral=True,allowed_mentions=discord.AllowedMentions.none())

    async def voice_channel(self, interaction, channel=None):
        if interaction.user.id != OWNER_ID:
            await self.voice_reply(interaction,"Only the Rockstar owner can manage voice locks.",True)
            return None
        if interaction.guild is None:
            await self.voice_reply(interaction,"Use this command in a server.",True)
            return None
        if channel is None:
            voice=getattr(interaction.user,"voice",None)
            channel=voice.channel if voice else None
        if not isinstance(channel,discord.VoiceChannel) or channel.guild.id != interaction.guild_id:
            await self.voice_reply(interaction,"Join a voice channel or select one in this server.",True)
            return None
        return channel

    def voice_exempt(self, member):
        # Retain Rockstar and server-owner immunity. Administrator alone
        # does not grant an exemption.
        return member.id in (OWNER_ID,member.guild.owner_id,self.bot.user.id)

    def voice_allowed(self, member, allowed):
        return member.id in allowed or self.voice_exempt(member)

    async def disconnect_unlisted(self, member, channel, allowed):
        if self.voice_allowed(member,allowed):
            return True
        voice=member.voice
        if voice is None or voice.channel is None or voice.channel.id != channel.id:
            return True
        try:
            await member.move_to(None,reason="Rockstar voice channel lock")
            logging.getLogger(__name__).info("VC lock disconnected guild=%s channel=%s member=%s",member.guild.id,channel.id,member.id)
            return True
        except discord.HTTPException as exc:
            logging.getLogger(__name__).warning(
                "VC lock disconnect failed guild=%s channel=%s member=%s error=%s",
                member.guild.id,channel.id,member.id,type(exc).__name__)
            return False

    async def save_voice_lock(self, key, allowed, grandfathered=None):
        if grandfathered is None:
            grandfathered=self.voice_grandfathered.get(key,set())
        async with self.bot.get_cog("Economy").db.pool.acquire() as c:
            await c.execute("""INSERT INTO rc_voice_locks(guild_id,channel_id,allowed_ids,grandfathered_ids)
                VALUES($1,$2,$3,$4) ON CONFLICT(guild_id,channel_id)
                DO UPDATE SET allowed_ids=EXCLUDED.allowed_ids,
                    grandfathered_ids=EXCLUDED.grandfathered_ids""",*key,sorted(allowed),sorted(grandfathered))
        self.voice_locks[key]=set(allowed)
        self.voice_grandfathered[key]=set(grandfathered)

    def effective_voice_allowlist(self,key):
        return self.voice_locks[key] | self.voice_grandfathered.get(key,set())

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        if before.channel == after.channel:
            return
        async with self.voice_lock_guard:
            if before.channel is not None:
                previous_key=(member.guild.id,before.channel.id)
                staying=self.voice_grandfathered.get(previous_key,set())
                if member.id in staying:
                    remaining=staying-{member.id}
                    # Revoke in memory immediately, including if persistence fails.
                    self.voice_grandfathered[previous_key]=remaining
                    try:
                        await self.save_voice_lock(previous_key,self.voice_locks[previous_key],remaining)
                    except Exception:
                        logging.getLogger(__name__).exception("Failed to persist VC departure")
            channel=after.channel
            if channel is not None:
                key=(member.guild.id,channel.id)
                if key in self.voice_locks:
                    await self.disconnect_unlisted(member,channel,self.effective_voice_allowlist(key))

    async def sweep_voice_locks(self):
        for key in list(self.voice_locks):
            async with self.voice_lock_guard:
                if key not in self.voice_locks:
                    continue
                guild=self.bot.get_guild(key[0])
                if guild is None or guild.unavailable:
                    continue
                channel=guild.get_channel(key[1])
                if not isinstance(channel,discord.VoiceChannel):
                    continue
                occupants=list(channel.members)
                staying=self.voice_grandfathered.get(key,set())
                remaining=staying & {member.id for member in occupants}
                if remaining != staying:
                    self.voice_grandfathered[key]=remaining
                    try:
                        await self.save_voice_lock(key,self.voice_locks[key],remaining)
                    except Exception:
                        logging.getLogger(__name__).exception("Failed to persist VC reconciliation")
                allowed=self.effective_voice_allowlist(key)
                for member in occupants:
                    await self.disconnect_unlisted(member,channel,allowed)

    async def voice_sweep_loop(self):
        await self.bot.wait_until_ready()
        while not self.bot.is_closed():
            try:
                if self.bot.is_ready():
                    await self.sweep_voice_locks()
            except Exception:
                logging.getLogger(__name__).exception("Voice-lock reconciliation failed")
            await asyncio.sleep(5)

    @discord.app_commands.guild_only()
    @discord.app_commands.command(name="vclock",description="Lock your current voice channel to its existing occupants")
    async def vclock(self, interaction: discord.Interaction):
        channel=await self.voice_channel(interaction)
        if channel is None:
            return
        me=interaction.guild.me
        if me is None or not channel.permissions_for(me).move_members:
            await self.voice_reply(interaction,"I need Move Members in that voice channel.",True)
            return
        await interaction.response.defer(ephemeral=True)
        key=(interaction.guild_id,channel.id)
        async with self.voice_lock_guard:
            if key in self.voice_locks:
                await self.voice_reply(interaction,"This voice channel is already locked.",True)
                return
            voice=interaction.user.voice
            if voice is None or voice.channel != channel:
                await self.voice_reply(interaction,"Stay in the voice channel while locking it.",True)
                return
            staying={member.id for member in channel.members}
            await self.save_voice_lock(key,set(),staying)
            allowed=self.effective_voice_allowlist(key)
            failures=0
            for member in list(channel.members):
                if not await self.disconnect_unlisted(member,channel,allowed):
                    failures+=1
        message=f"{channel.mention} locked. {len(staying)} existing occupants may stay until they leave. Only explicitly whitelisted users may rejoin. New unlisted joins will be disconnected."
        if failures:
            message+=f" Discord refused {failures} disconnect(s); check bot permissions."
        await self.voice_reply(interaction,message)

    @discord.app_commands.guild_only()
    @discord.app_commands.command(name="vcwhitelist",description="Allow a member into a locked voice channel")
    @discord.app_commands.describe(user="Member to allow",channel="Locked voice channel (defaults to your current VC)")
    async def vcwhitelist(self, interaction: discord.Interaction, user: discord.Member,
                          channel: discord.VoiceChannel=None):
        channel=await self.voice_channel(interaction,channel)
        if channel is None:
            return
        await interaction.response.defer(ephemeral=True)
        key=(interaction.guild_id,channel.id)
        async with self.voice_lock_guard:
            allowed=self.voice_locks.get(key)
            if allowed is None:
                await self.voice_reply(interaction,"That voice channel is not locked.",True)
                return
            await self.save_voice_lock(key,allowed | {user.id})
        await self.voice_reply(interaction,f"{user.mention} is now whitelisted for {channel.mention}. Normal Discord channel permissions still apply.")

    @discord.app_commands.guild_only()
    @discord.app_commands.command(name="vcunwhitelist",description="Revoke a member's access to a locked voice channel")
    @discord.app_commands.describe(user="Member to remove",channel="Locked voice channel (defaults to your current VC)")
    async def vcunwhitelist(self, interaction: discord.Interaction, user: discord.Member,
                            channel: discord.VoiceChannel=None):
        channel=await self.voice_channel(interaction,channel)
        if channel is None:
            return
        if self.voice_exempt(user):
            await self.voice_reply(interaction,"Rockstar and server owners retain voice-lock immunity.",True)
            return
        await interaction.response.defer(ephemeral=True)
        key=(interaction.guild_id,channel.id)
        async with self.voice_lock_guard:
            allowed=self.voice_locks.get(key)
            if allowed is None:
                await self.voice_reply(interaction,"That voice channel is not locked.",True)
                return
            updated=allowed-{user.id}
            remaining=self.voice_grandfathered.get(key,set())-{user.id}
            await self.save_voice_lock(key,updated,remaining)
            disconnected=await self.disconnect_unlisted(user,channel,updated | remaining)
        message=f"{user.mention} is no longer allowed in {channel.mention}."
        if not disconnected:
            await self.voice_reply(interaction,message+" Discord denied the immediate disconnect; check my Move Members permission.",True)
            return
        await self.voice_reply(interaction,message)

    @discord.app_commands.guild_only()
    @discord.app_commands.command(name="vcunlock",description="Unlock a voice channel and clear its voice whitelist")
    @discord.app_commands.describe(channel="Locked voice channel (defaults to your current VC)")
    async def vcunlock(self, interaction: discord.Interaction, channel: discord.VoiceChannel=None):
        channel=await self.voice_channel(interaction,channel)
        if channel is None:
            return
        await interaction.response.defer(ephemeral=True)
        key=(interaction.guild_id,channel.id)
        async with self.voice_lock_guard:
            if key not in self.voice_locks:
                await self.voice_reply(interaction,"That voice channel is not locked.",True)
                return
            async with self.bot.get_cog("Economy").db.pool.acquire() as c:
                await c.execute("DELETE FROM rc_voice_locks WHERE guild_id=$1 AND channel_id=$2",*key)
            self.voice_locks.pop(key,None)
            self.voice_grandfathered.pop(key,None)
        await self.voice_reply(interaction,f"{channel.mention} unlocked. The temporary whitelist has been cleared.")


    # Jail uses member-specific permissions so other role grants do not override
    # the restriction. Existing roles and unrelated permission bits are preserved.
    JAIL_FIELDS=("view_channel","send_messages","read_message_history","connect")

    def jail_pool(self):
        return self.bot.get_cog("Economy").db.pool

    async def jail_authorized(self, interaction):
        if interaction.guild is None or interaction.user.id not in (OWNER_ID,interaction.guild.owner_id):
            await self.voice_reply(interaction,"Only Rockstar or server owners may manage jail.",True)
            return False
        owner=self.bot.get_cog("Owner")
        if owner is not None and await owner.safety_is_enabled(interaction.guild_id):
            await self.voice_reply(interaction,"Disable emergency safety mode before changing jail state.",True)
            return False
        return True

    def jail_channels(self,guild):
        return [c for c in guild.channels if not isinstance(c,discord.CategoryChannel)]

    async def jail_record(self,guild_id,user_id):
        async with self.jail_pool().acquire() as c:
            return await c.fetchrow("SELECT * FROM rc_jail_members WHERE guild_id=$1 AND member_id=$2",guild_id,user_id)

    async def apply_jail_channel(self,member,channel,jail_id):
        wanted=(True,True,True,None) if channel.id==jail_id else (False,False,None,False)
        key=(member.guild.id,member.id,channel.id)
        overwrite=channel.overwrites_for(member)
        previous=tuple(getattr(overwrite,field) for field in self.JAIL_FIELDS)
        async with self.jail_pool().acquire() as c:
            await c.execute("""INSERT INTO rc_jail_overwrites VALUES($1,$2,$3,$4,$5,$6,$7)
                ON CONFLICT(guild_id,member_id,channel_id) DO NOTHING""",*key,*previous)
        for field,value in zip(self.JAIL_FIELDS,wanted):
            if value is not None:
                setattr(overwrite,field,value)
        if tuple(getattr(overwrite,field) for field in self.JAIL_FIELDS)!=previous:
            await channel.set_permissions(member,overwrite=overwrite,reason="Rockstar jail")

    async def restore_jail(self,member,record):
        guild=member.guild
        key=(guild.id,member.id)
        # Mark restoring before Discord edits; a partial release remains retriable.
        async with self.jail_pool().acquire() as c:
            await c.execute("UPDATE rc_jail_members SET status='restoring' WHERE guild_id=$1 AND member_id=$2",*key)
            rows=await c.fetch("SELECT * FROM rc_jail_overwrites WHERE guild_id=$1 AND member_id=$2",*key)
        failures=0
        for row in rows:
            channel=guild.get_channel(row["channel_id"])
            if channel is not None:
                try:
                    overwrite=channel.overwrites_for(member)
                    fields=self.JAIL_FIELDS
                    previous=(row["previous_view"],row["previous_send"],row["previous_history"],row["previous_connect"])
                    changed_fields=(0,1,2) if channel.id==record["channel_id"] else (0,1,3)
                    for index in changed_fields:
                        setattr(overwrite,fields[index],previous[index])
                    await channel.set_permissions(member,overwrite=None if overwrite.is_empty() else overwrite,reason="Rockstar unjail")
                except discord.HTTPException:
                    failures+=1
                    continue
            async with self.jail_pool().acquire() as c:
                await c.execute("DELETE FROM rc_jail_overwrites WHERE guild_id=$1 AND member_id=$2 AND channel_id=$3",*key,row["channel_id"])
        role=guild.get_role(record["role_id"])
        if role is not None and role in member.roles:
            try:
                await member.remove_roles(role,reason="Rockstar unjail")
            except discord.HTTPException:
                failures+=1
        if not failures:
            async with self.jail_pool().acquire() as c:
                await c.execute("DELETE FROM rc_jail_members WHERE guild_id=$1 AND member_id=$2",*key)
        return failures

    @discord.app_commands.guild_only()
    @discord.app_commands.command(name="jailsetup",description="Configure a dedicated jail channel and role")
    @discord.app_commands.describe(channel="Optional existing jail text channel; omit to create one")
    async def jailsetup(self,interaction:discord.Interaction,channel:discord.TextChannel=None):
        if not await self.jail_authorized(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        guild=interaction.guild
        me=guild.me
        if me is None or not (me.guild_permissions.manage_roles and me.guild_permissions.manage_channels):
            await self.voice_reply(interaction,"I need Manage Roles and Manage Channels permissions.",True)
            return
        async with self.jail_guard:
            async with self.jail_pool().acquire() as c:
                active=await c.fetchval("SELECT COUNT(*) FROM rc_jail_members WHERE guild_id=$1",guild.id)
                current=await c.fetchrow("SELECT * FROM rc_jail_config WHERE guild_id=$1",guild.id)
            if active:
                await self.voice_reply(interaction,"Release all jailed members before changing setup.",True)
                return
            old_channel=guild.get_channel(current["channel_id"]) if current else None
            old_role=guild.get_role(current["role_id"]) if current else None
            if channel is None and isinstance(old_channel,discord.TextChannel):
                channel=old_channel
            role=old_role if old_role is not None and not old_role.managed and old_role.permissions.value==0 and old_role<me.top_role else None
            created_role=False
            created_channel=False
            try:
                if role is None:
                    role=await guild.create_role(name="Rockstar Jail",permissions=discord.Permissions.none(),reason="Rockstar jail setup")
                    created_role=True
                if channel is None:
                    overwrites={guild.default_role:discord.PermissionOverwrite(view_channel=False),
                                me:discord.PermissionOverwrite(view_channel=True,send_messages=True,read_message_history=True)}
                    channel=await guild.create_text_channel("jail",overwrites=overwrites,reason="Rockstar jail setup")
                    created_channel=True
                perms=channel.permissions_for(me)
                if not (perms.manage_roles and perms.view_channel and perms.send_messages and perms.read_message_history):
                    raise ValueError("I need access and Manage Roles in the selected jail channel.")
                async with self.jail_pool().acquire() as c:
                    await c.execute("""INSERT INTO rc_jail_config VALUES($1,$2,$3)
                        ON CONFLICT(guild_id) DO UPDATE SET channel_id=EXCLUDED.channel_id,role_id=EXCLUDED.role_id""",guild.id,channel.id,role.id)
            except (discord.HTTPException,ValueError):
                for obj,created in ((channel,created_channel),(role,created_role)):
                    if created:
                        try:
                            await obj.delete(reason="Rockstar jail setup rollback")
                        except discord.HTTPException:
                            pass
                await self.voice_reply(interaction,"Jail setup failed. Check my role, Manage Roles and Manage Channels permissions.",True)
                return
        await self.voice_reply(interaction,f"Jail configured: {channel.mention} • Role: {role.mention}. Use /jail to view the list or select a member.")

    @discord.app_commands.guild_only()
    @discord.app_commands.command(name="jail",description="Jail a member, or view the jail list without selecting a member")
    @discord.app_commands.describe(user="Member to jail (omit to list prisoners)",reason="Reason for jailing")
    async def jail(self,interaction:discord.Interaction,user:discord.Member=None,reason:str="No reason provided"):
        if not await self.jail_authorized(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        guild=interaction.guild
        async with self.jail_guard:
            if user is None:
                async with self.jail_pool().acquire() as c:
                    rows=await c.fetch("SELECT member_id,reason,status FROM rc_jail_members WHERE guild_id=$1 ORDER BY member_id LIMIT 25",guild.id)
                    count=await c.fetchval("SELECT COUNT(*) FROM rc_jail_members WHERE guild_id=$1",guild.id)
                lines=[f"<@{r['member_id']}> — {r['status']}: {r['reason'][:90]}" for r in rows]
                await self.voice_reply(interaction,f"{count} jailed member(s)."+("\n"+"\n".join(lines) if lines else "")+("\nShowing first 25." if count>25 else ""))
                return
            me=guild.me
            if me is None or not me.guild_permissions.manage_roles:
                await self.voice_reply(interaction,"I need Manage Roles permission.",True)
                return
            if (user.id in (OWNER_ID,guild.owner_id,interaction.user.id,me.id) or user.bot or user.guild_permissions.administrator
                or user.top_role>=me.top_role or (interaction.user.id!=guild.owner_id and user.top_role>=interaction.user.top_role)):
                await self.voice_reply(interaction,"I cannot jail owners, bots, administrators, yourself, or members above the permitted role hierarchy.",True)
                return
            if await self.jail_record(guild.id,user.id):
                await self.voice_reply(interaction,"This member already has a jail record. Use /unjail to release or recover it.",True)
                return
            async with self.jail_pool().acquire() as c:
                config=await c.fetchrow("SELECT * FROM rc_jail_config WHERE guild_id=$1",guild.id)
            if config is None:
                await self.voice_reply(interaction,"Run /jailsetup first.",True)
                return
            channel=guild.get_channel(config["channel_id"])
            role=guild.get_role(config["role_id"])
            if (not isinstance(channel,discord.TextChannel) or role is None or role.managed or role.permissions.value or role>=me.top_role
                or role in user.roles):
                await self.voice_reply(interaction,"The jail setup is missing, unsafe, or the member already has the jail role. Check /jailsetup.",True)
                return
            channels=self.jail_channels(guild)
            if any(not ch.permissions_for(me).manage_roles for ch in channels):
                await self.voice_reply(interaction,"I need Manage Roles in every server channel to enforce jail safely.",True)
                return
            if user.voice and user.voice.channel and not user.voice.channel.permissions_for(me).move_members:
                await self.voice_reply(interaction,"I need Move Members in the member's current voice channel.",True)
                return
            reason=reason.strip()[:300] or "No reason provided"
            async with self.jail_pool().acquire() as c:
                await c.execute("INSERT INTO rc_jail_members(guild_id,member_id,channel_id,role_id,reason) VALUES($1,$2,$3,$4,$5)",
                    guild.id,user.id,channel.id,role.id,reason)
            record=await self.jail_record(guild.id,user.id)
            try:
                await user.add_roles(role,reason="Rockstar jail")
                for ch in channels:
                    await self.apply_jail_channel(user,ch,channel.id)
                if user.voice and user.voice.channel:
                    await user.move_to(None,reason="Rockstar jail")
            except Exception as exc:
                logging.getLogger(__name__).warning("Jail failed: %s",type(exc).__name__)
                failures=await self.restore_jail(user,record)
                await self.voice_reply(interaction,"Jail failed; "+("restoration is incomplete. Retry /unjail." if failures else "the previous access was restored."),True)
                return
        await self.voice_reply(interaction,f"{user.mention} was jailed in {channel.mention}. Reason: {reason}. Use /unjail to release.")

    @discord.app_commands.guild_only()
    @discord.app_commands.command(name="unjail",description="Release a jailed member and restore previous access")
    async def unjail(self,interaction:discord.Interaction,user:discord.Member):
        if not await self.jail_authorized(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        async with self.jail_guard:
            record=await self.jail_record(interaction.guild_id,user.id)
            if record is None:
                await self.voice_reply(interaction,"This member is not jailed.",True)
                return
            failures=await self.restore_jail(user,record)
        await self.voice_reply(interaction,
            "Release incomplete. The remaining backup was retained; check my permissions and retry /unjail." if failures
            else f"{user.mention} was released and their previous access restored.",bool(failures))

    @commands.Cog.listener()
    async def on_guild_channel_create(self,channel):
        if isinstance(channel,discord.CategoryChannel):
            return
        async with self.jail_guard:
            async with self.jail_pool().acquire() as c:
                rows=await c.fetch("SELECT * FROM rc_jail_members WHERE guild_id=$1 AND status='active'",channel.guild.id)
            for row in rows:
                member=channel.guild.get_member(row["member_id"])
                if member is not None and not member.guild_permissions.administrator:
                    try:
                        await self.apply_jail_channel(member,channel,row["channel_id"])
                    except discord.HTTPException:
                        logging.getLogger(__name__).warning("Could not enforce jail in newly created channel %s",channel.id)

    async def reapply_jail_on_join(self,member):
        async with self.jail_guard:
            record=await self.jail_record(member.guild.id,member.id)
            if record is None:
                return
            if record["status"]=="restoring":
                await self.restore_jail(member,record)
                return
            if member.guild_permissions.administrator:
                logging.getLogger(__name__).warning("Cannot enforce jail for returning administrator %s",member.id)
                return
            role=member.guild.get_role(record["role_id"])
            if role is not None and role not in member.roles:
                await member.add_roles(role,reason="Rockstar jail rejoin")
            for channel in self.jail_channels(member.guild):
                await self.apply_jail_channel(member,channel,record["channel_id"])


async def setup(bot):
    await bot.add_cog(
        Moderation(bot)
    )
