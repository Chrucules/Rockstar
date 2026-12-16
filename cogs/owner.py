import json
import os
import asyncio

import discord
from discord.ext import commands

import config
from utils.embeds import section_helpers
create_embed, success, error, info = section_helpers("Security")
from utils.safety_store import SafetyStore


DATABASE_PATH = os.getenv("ROCKSTAR_SAFETY_DB_PATH","database/safety.db")

LOCKED_PERMISSIONS = (
    "send_messages",
    "add_reactions",
    "connect",
    "speak",
    "stream",
    "create_public_threads",
    "create_private_threads",
    "send_messages_in_threads",
)


class Owner(commands.Cog):

    def __init__(self, bot):
        self.bot = bot
        self.db_path = DATABASE_PATH
        self.switch_lock=asyncio.Lock()
        self.safety_lock=asyncio.Lock()


    async def cog_load(self):
        economy=self.bot.get_cog("Economy")
        self.safety_store=SafetyStore(economy.db.pool)
        await self.safety_store.initialize(self.db_path)
        config.SAFETY_MODE=await self.safety_store.any_enabled()
        async with economy.db.pool.acquire() as c,c.transaction():
            await c.execute("""CREATE TABLE IF NOT EXISTS rc_bot_switch (
                singleton BOOLEAN PRIMARY KEY CHECK(singleton),enabled BOOLEAN NOT NULL)""")
            await c.execute("INSERT INTO rc_bot_switch VALUES(TRUE,TRUE) ON CONFLICT DO NOTHING")
            config.BOT_ENABLED=await c.fetchval("SELECT enabled FROM rc_bot_switch WHERE singleton")



    def is_owner(self, user):
        return user.id == config.OWNER_ID


    def is_exempt(self, member, guild):
        return (
            member.id == config.OWNER_ID
            or member.id == guild.owner_id
            or member.id == self.bot.user.id
        )


    def serialize_overwrites(self, channel):
        saved = []

        for target, overwrite in channel.overwrites.items():
            allow, deny = overwrite.pair()

            saved.append({
                "type": "role" if isinstance(target, discord.Role) or getattr(target, "type", None) is discord.Role else "member",
                "id": target.id,
                "allow": allow.value,
                "deny": deny.value
            })

        return json.dumps(saved)


    def deserialize_overwrites(self, guild, raw_data):
        restored = {}

        for item in json.loads(raw_data):
            if item["type"] == "role":
                target = guild.get_role(item["id"])
            else:
                target = guild.get_member(item["id"]) or discord.Object(id=item["id"], type=discord.Member)

            # Deleted roles can no longer receive an overwrite.
            if target is None:
                continue

            allow = discord.Permissions(item["allow"])
            deny = discord.Permissions(item["deny"])

            restored[target] = discord.PermissionOverwrite.from_pair(
                allow,
                deny
            )

        return restored


    async def safety_is_enabled(self, guild_id):
        return await self.safety_store.enabled(guild_id)


    async def enable_safety(self, guild):
        if await self.safety_is_enabled(guild.id):
            return False, "Safety mode is already enabled."

        role_failures = []
        channel_failures = []

        # Commit the complete original state before issuing any Discord edits.
        saved_members = [
            (member.id, json.dumps([role.id for role in member.roles if role != guild.default_role]))
            for member in guild.members if not self.is_exempt(member, guild)
        ]
        saved_channels = [
            (channel.id, self.serialize_overwrites(channel)) for channel in guild.channels
        ]
        if not await self.safety_store.save(guild.id, saved_members, saved_channels):
            return False, "Safety mode is already enabled."

        config.SAFETY_MODE = True
        # Strip manageable roles
        bot_member = guild.me

        for member in guild.members:
            if self.is_exempt(member, guild):
                continue

            removable_roles = [
                role
                for role in member.roles
                if (
                    role != guild.default_role
                    and not role.managed
                    and role < bot_member.top_role
                )
            ]

            if not removable_roles:
                continue

            try:
                await member.remove_roles(
                    *removable_roles,
                    reason="Rockstar safety mode enabled"
                )
            except (discord.Forbidden, discord.HTTPException):
                role_failures.append(member.id)

        # Lock every channel
        for channel in guild.channels:
            try:
                overwrites = dict(channel.overwrites)

                everyone_overwrite = overwrites.get(
                    guild.default_role,
                    discord.PermissionOverwrite()
                )

                for permission in LOCKED_PERMISSIONS:
                    setattr(everyone_overwrite, permission, False)

                overwrites[guild.default_role] = everyone_overwrite

                # Remove any direct permission that could let another
                # member bypass the @everyone lock.
                for target, overwrite in list(overwrites.items()):
                    if not isinstance(target, discord.Member):
                        continue

                    if self.is_exempt(target, guild):
                        continue

                    for permission in LOCKED_PERMISSIONS:
                        setattr(overwrite, permission, False)

                    overwrites[target] = overwrite

                # Explicitly allow the configured owner.
                owner_member = guild.get_member(config.OWNER_ID)

                if owner_member:
                    owner_overwrite = overwrites.get(
                        owner_member,
                        discord.PermissionOverwrite()
                    )

                    owner_overwrite.view_channel = True
                    owner_overwrite.send_messages = True
                    owner_overwrite.add_reactions = True
                    owner_overwrite.connect = True
                    owner_overwrite.speak = True
                    owner_overwrite.stream = True
                    owner_overwrite.create_public_threads = True
                    owner_overwrite.create_private_threads = True
                    owner_overwrite.send_messages_in_threads = True

                    overwrites[owner_member] = owner_overwrite

                await channel.edit(
                    overwrites=overwrites,
                    reason="Rockstar safety mode enabled"
                )

            except (discord.Forbidden, discord.HTTPException, TypeError):
                channel_failures.append(channel.id)

        message = (
            "Safety mode enabled.\n"
            f"Role failures: `{len(role_failures)}`\n"
            f"Channel failures: `{len(channel_failures)}`"
        )

        return True, message


    async def disable_safety(self, guild):
        if not await self.safety_is_enabled(guild.id):
            return False, "Safety mode is not enabled."

        role_failures = []
        channel_failures = []

        backup = await self.safety_store.read(guild.id)
        if backup is None:
            return False, "Safety mode is not enabled."
        generation, saved_members, saved_channels = backup

        bot_member = guild.me

        # Restore member roles
        for member_id, raw_role_ids in saved_members:
            member = guild.get_member(member_id)

            if member is None:
                try:
                    member = await guild.fetch_member(member_id)
                except discord.NotFound:
                    continue  # The member left the server.
                except discord.HTTPException:
                    role_failures.append(member_id)
                    continue
            if self.is_exempt(member, guild):
                continue

            roles_to_restore = []
            existing = {role.id for role in member.roles}

            for role_id in json.loads(raw_role_ids):
                role = guild.get_role(role_id)
                if role is None or role.managed or role_id in existing:
                    continue
                if role < bot_member.top_role:
                    roles_to_restore.append(role)
                else:
                    # Do not discard the backup if hierarchy prevents restoration.
                    if member_id not in role_failures:
                        role_failures.append(member_id)

            if not roles_to_restore:
                continue

            try:
                await member.add_roles(
                    *roles_to_restore,
                    reason="Rockstar safety mode disabled"
                )
            except (discord.Forbidden, discord.HTTPException):
                if member.id not in role_failures:
                    role_failures.append(member.id)

        # Restore exact channel overwrites
        for channel_id, raw_overwrites in saved_channels:
            channel = guild.get_channel(channel_id)

            if channel is None:
                continue

            try:
                restored = self.deserialize_overwrites(
                    guild,
                    raw_overwrites
                )

                await channel.edit(
                    overwrites=restored,
                    reason="Rockstar safety mode disabled"
                )

            except (
                discord.Forbidden,
                discord.HTTPException,
                TypeError,
                json.JSONDecodeError
            ):
                channel_failures.append(channel.id)

        if not role_failures and not channel_failures:
            if not await self.safety_store.clear(guild.id, generation):
                return False, "The backup changed during restoration; please retry."
            config.SAFETY_MODE=await self.safety_store.any_enabled()

            return True, "Safety mode disabled. Roles and channels restored."

        return False, (
            "Safety restoration was only partially completed.\n"
            f"Role failures: `{len(role_failures)}`\n"
            f"Channel failures: `{len(channel_failures)}`\n\n"
            "The backup was kept so `/safety off` can be tried again."
        )


    @discord.app_commands.command(
        name="bot",
        description="Turn Rockstar on or off"
    )
    @discord.app_commands.describe(status="on or off")
    async def control_bot(
        self,
        interaction: discord.Interaction,
        status: str
    ):
        if not self.is_owner(interaction.user):
            await interaction.response.send_message(
                embed=error("Only the Rockstar owner can use this command."),
                ephemeral=True
            )
            return

        status = status.lower().strip()

        if status not in ("on","off"):
            await interaction.response.send_message(embed=error("Use `/bot on` or `/bot off`."),ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        async with self.switch_lock:
            economy=self.bot.get_cog("Economy")
            enabled=status=="on"
            async with economy.db.pool.acquire() as c:
                await c.execute("UPDATE rc_bot_switch SET enabled=$1 WHERE singleton",enabled)
            config.BOT_ENABLED=enabled
        await interaction.followup.send(embed=success(f"Rockstar is now {'enabled' if enabled else 'disabled'}."),ephemeral=True)


    @discord.app_commands.command(
        name="safety",
        description="Enable or disable server safety mode"
    )
    @discord.app_commands.describe(status="on or off")
    async def safety(
        self,
        interaction: discord.Interaction,
        status: str
    ):
        if not self.is_owner(interaction.user):
            await interaction.response.send_message(
                embed=error("Only the Rockstar owner can use this command."),
                ephemeral=True
            )
            return

        if interaction.guild is None:
            await interaction.response.send_message(
                embed=error("This command can only be used in a server."),
                ephemeral=True
            )
            return

        status = status.lower().strip()

        if status not in ("on", "off"):
            await interaction.response.send_message(
                embed=error("Use `/safety on` or `/safety off`."),
                ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)

        # Serialize safety changes so overlapping requests cannot replace backups.
        async with self.safety_lock:
            if status == "on":
                worked, message = await self.enable_safety(interaction.guild)
            else:
                worked, message = await self.disable_safety(interaction.guild)

        embed = success(message) if worked else error(message)

        await interaction.followup.send(
            embed=embed,
            ephemeral=True
        )


async def setup(bot):
    await bot.add_cog(Owner(bot))
