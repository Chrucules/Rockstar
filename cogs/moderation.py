import discord
from discord.ext import commands
import asyncio
import logging
import re
import time
from collections import OrderedDict
from datetime import timedelta

from utils.embeds import section_helpers
create_embed, success, error, info = section_helpers("Security")
from utils.permissions import can_target
from config import OWNER_ID


_BLOCKED_PHRASES = re.compile(r"\b(?:lily|at\s+ease)\b", re.IGNORECASE)


class Moderation(commands.Cog):

    def __init__(self, bot):
        self.bot=bot
        self.ragebait_tasks={}
        self.deleted_messages=OrderedDict()
        self.edited_messages=OrderedDict()
        self.channel_lock=asyncio.Lock()
        self.voice_lock_guard=asyncio.Lock()
        self.voice_locks={}
        self.voice_grandfathered={}
        self.voice_sweep_task=None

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
        task=self.ragebait_tasks.get((message.guild.id,message.author.id))
        if task and not task.done():
            try:
                await message.delete()
            except discord.HTTPException:
                pass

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


        await interaction.response.send_message(
            embed=success(
                f"{user.mention} kicked."
            )
        )



    @discord.app_commands.guild_only()
    @discord.app_commands.command(
        name="ban",
        description="Ban a user"
    )
    @discord.app_commands.checks.has_permissions(ban_members=True)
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


    async def ragebait_loop(self,guild,user_id,moderator_id):
        key=(guild.id,user_id)
        try:
            while True:
                member=guild.get_member(user_id)
                moderator=guild.get_member(moderator_id)
                if member is None or moderator is None or not moderator.guild_permissions.moderate_members:
                    return
                allowed,_=can_target(moderator,member)
                if not allowed:
                    return
                # Never clear or shorten an independently applied normal mute.
                if not member.is_timed_out():
                    await member.timeout(timedelta(seconds=5),reason="Rockstar ragebait")
                await asyncio.sleep(10)
        except discord.HTTPException:
            logging.getLogger(__name__).warning("Ragebait task stopped: Discord refused timeout")
        finally:
            if self.ragebait_tasks.get(key) is asyncio.current_task():
                self.ragebait_tasks.pop(key,None)

    @discord.app_commands.guild_only()
    @discord.app_commands.command(name="ragebait",description="Silently ragebait a user")
    @discord.app_commands.checks.has_permissions(moderate_members=True)
    async def ragebait(self,interaction,user:discord.Member):
        allowed,msg=can_target(interaction.user,user)
        if not allowed:
            await interaction.response.send_message(embed=error(msg),ephemeral=True)
            return
        key=(interaction.guild_id,user.id)
        if key in self.ragebait_tasks:
            await interaction.response.send_message(embed=error("Ragebait is already active."),ephemeral=True)
            return
        self.ragebait_tasks[key]=asyncio.create_task(self.ragebait_loop(interaction.guild,user.id,interaction.user.id))
        await interaction.response.send_message(embed=success("Ragebait enabled silently."),ephemeral=True)

    @discord.app_commands.guild_only()
    @discord.app_commands.command(name="unragebait",description="Disable ragebait")
    @discord.app_commands.checks.has_permissions(moderate_members=True)
    async def unragebait(self,interaction,user:discord.Member):
        allowed,msg=can_target(interaction.user,user)
        if not allowed:
            await interaction.response.send_message(embed=error(msg),ephemeral=True)
            return
        task=self.ragebait_tasks.pop((interaction.guild_id,user.id),None)
        if task is None:
            await interaction.response.send_message(embed=error("Ragebait is not active."),ephemeral=True)
            return
        task.cancel()
        # The brief timeout expires naturally; do not remove normal mutes.
        await interaction.response.send_message(embed=success("Ragebait disabled. Any five-second timeout will expire naturally."),ephemeral=True)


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


async def setup(bot):
    await bot.add_cog(
        Moderation(bot)
    )
