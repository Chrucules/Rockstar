"""Opt-in anti-raid and anti-nuke protection. No automatic bans or server wipes."""
import asyncio
import logging
import time
from collections import OrderedDict
from dataclasses import replace
from datetime import timedelta

import discord
from discord import app_commands
from discord.ext import commands

import config
from utils.embeds import branded_embed
from utils.protection import ProtectionStore, Windows, audit_weight, dangerous, defaults

log = logging.getLogger(__name__)
RAID_DURATION = 300
RAID_TIMEOUT = timedelta(minutes=10)
NUKE_COOLDOWN = 20


class Protection(commands.Cog):
    antiraid = app_commands.Group(name="antiraid", description="Manage join-raid protection",
                                  guild_only=True, default_permissions=discord.Permissions(administrator=True))
    antinuke = app_commands.Group(name="antinuke", description="Manage destructive-action protection",
                                  guild_only=True, default_permissions=discord.Permissions(administrator=True))

    def __init__(self, bot):
        self.bot = bot
        self.store = None
        self.settings = {}
        self.joins = Windows()
        self.actions = Windows()
        self.raid_until = {}
        self.attempted = OrderedDict()
        self.seen_audits = OrderedDict()
        self.config_guard = asyncio.Lock()
        # Serialize responses per guild, without accumulating an unlimited lock dictionary.
        self.guards = [asyncio.Lock() for _ in range(32)]

    async def cog_load(self):
        self.store = ProtectionStore(self.bot.get_cog("Economy").db.pool)
        self.settings = await self.store.initialize()

    def setting(self, guild_id, module):
        return self.settings.get((guild_id, module), defaults(module))

    def immune(self, guild, user_id, settings=None):
        return (user_id in {config.OWNER_ID, guild.owner_id, self.bot.user.id}
                or settings is not None and user_id in settings.trusted)

    def card(self, title, description):
        return branded_embed(title=title, description=description, section="Security")

    async def reply(self, interaction, title, description):
        kwargs = dict(embed=self.card(title, description), ephemeral=True,
                      allowed_mentions=discord.AllowedMentions.none())
        if interaction.response.is_done():
            await interaction.followup.send(**kwargs)
        else:
            await interaction.response.send_message(**kwargs)

    async def authorized(self, interaction):
        if interaction.guild is None or interaction.user.id not in (config.OWNER_ID, interaction.guild.owner_id):
            await self.reply(interaction, "Access denied", "Only the server owner or Rockstar owner may change protection settings.")
            return False
        return True

    async def save(self, guild_id, module, settings):
        await self.store.save(guild_id, module, settings)
        self.settings[guild_id, module] = settings
        if module == "antiraid":
            self.joins.clear_guild(guild_id)
            self.raid_until.pop(guild_id, None)
        else:
            self.actions.clear_guild(guild_id)

    async def enable(self, interaction, module, channel, threshold, window, enforce, age_hours=None):
        if not await self.authorized(interaction):
            return
        guild = interaction.guild
        me = guild.me
        if me is None:
            return await self.reply(interaction, "Unavailable", "Rockstar's member data is unavailable.")
        permissions = me.guild_permissions
        missing = []
        if module == "antinuke":
            if not permissions.view_audit_log:
                missing.append("View Audit Log")
            if enforce and not permissions.manage_roles:
                missing.append("Manage Roles")
        elif enforce and not permissions.moderate_members:
            missing.append("Moderate Members")
        channel_permissions = channel.permissions_for(me)
        if not (channel_permissions.view_channel and channel_permissions.send_messages and channel_permissions.embed_links):
            missing.append("View Channel, Send Messages and Embed Links in the alert channel")
        if missing:
            return await self.reply(interaction, "Missing permissions", ", ".join(missing))
        await interaction.response.defer(ephemeral=True)
        async with self.config_guard:
            old = self.setting(guild.id, module)
            updated = replace(old, enabled=True, channel_id=channel.id,
                              threshold=threshold, window=window, enforce=enforce,
                              age_hours=old.age_hours if age_hours is None else age_hours)
            await self.save(guild.id, module, updated)
        await self.reply(interaction, module.title() + " enabled",
                         self.describe(guild.id, module) + "\nUse a private staff alert channel. Check Rockstar's role position.")

    async def disable(self, interaction, module):
        if not await self.authorized(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        async with self.config_guard:
            old = self.setting(interaction.guild_id, module)
            await self.save(interaction.guild_id, module, replace(old, enabled=False))
        await self.reply(interaction, module.title() + " disabled",
                         "Future automated responses are disabled. Existing timeouts and removed roles are not reversed.")

    def describe(self, guild_id, module):
        s = self.setting(guild_id, module)
        mode = ("Timeout" if module == "antiraid" else "Strip dangerous roles") if s.enforce else "Alert only"
        info = (f"**Status:** {'Enabled' if s.enabled else 'Disabled'}\n**Mode:** {mode}\n"
                f"**Threshold:** {s.threshold} {'joins' if module == 'antiraid' else 'actions'} in {s.window}s\n"
                f"**Alerts:** {f'<#{s.channel_id}>' if s.channel_id else 'Not configured'}")
        if module == "antiraid":
            active = self.raid_until.get(guild_id, 0) > time.monotonic()
            info += (f"\n**Raid response:** {'Active' if active else 'Idle'} · 5 minutes"
                     f"\n**Timeout eligibility:** {'All new arrivals' if s.age_hours == 0 else f'Accounts younger than {s.age_hours} hours'}"
                     "\n**Timeout duration:** 10 minutes")
        else:
            info += "\n**Trusted users:** " + (", ".join(f"<@{uid}>" for uid in s.trusted) or "None")
            info += "\nServer owner, Rockstar owner and Rockstar are always exempt."
        return info

    async def status(self, interaction, module):
        if not await self.authorized(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        description = self.describe(interaction.guild_id, module)
        rows = await self.store.recent(interaction.guild_id, module)
        if rows:
            description += "\n\n**Recent incidents**\n" + "\n".join(
                f"<t:{int(row['created_at'].timestamp())}:R> — {row['details'][:450]}" for row in rows[:3])
        await self.reply(interaction, module.title() + " status", description[:4000])

    @antiraid.command(name="on", description="Enable or configure raid detection and optional timed quarantine")
    @app_commands.describe(channel="Private staff alert channel", threshold="Joins needed to detect a raid",
                           window="Join window in seconds", age_hours="Timeout accounts younger than this; 0 = all new arrivals",
                           enforce="False for alerts only")
    async def raid_on(self, interaction: discord.Interaction, channel: discord.TextChannel,
                      threshold: app_commands.Range[int, 3, 30] = 5,
                      window: app_commands.Range[int, 5, 60] = 15,
                      age_hours: app_commands.Range[int, 0, 720] = 24, enforce: bool = True):
        await self.enable(interaction, "antiraid", channel, threshold, window, enforce, age_hours)

    @antiraid.command(name="off", description="Disable automatic raid protection")
    async def raid_off(self, interaction: discord.Interaction):
        await self.disable(interaction, "antiraid")

    @antiraid.command(name="status", description="View raid settings and recent incidents")
    async def raid_status(self, interaction: discord.Interaction):
        await self.status(interaction, "antiraid")

    @antinuke.command(name="on", description="Enable or configure destructive-action protection")
    @app_commands.describe(channel="Private staff alert channel", threshold="Suspicious actions by one actor",
                           window="Action window in seconds", enforce="False for alerts only")
    async def nuke_on(self, interaction: discord.Interaction, channel: discord.TextChannel,
                      threshold: app_commands.Range[int, 2, 30] = 3,
                      window: app_commands.Range[int, 5, 60] = 15, enforce: bool = True):
        await self.enable(interaction, "antinuke", channel, threshold, window, enforce)

    @antinuke.command(name="off", description="Disable automatic anti-nuke protection")
    async def nuke_off(self, interaction: discord.Interaction):
        await self.disable(interaction, "antinuke")

    @antinuke.command(name="status", description="View anti-nuke settings and recent incidents")
    async def nuke_status(self, interaction: discord.Interaction):
        await self.status(interaction, "antinuke")

    async def change_trust(self, interaction, user, add):
        if not await self.authorized(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        async with self.config_guard:
            old = self.setting(interaction.guild_id, "antinuke")
            trusted = set(old.trusted)
            if add:
                if len(trusted) >= 30 and user.id not in trusted:
                    return await self.reply(interaction, "Trust list full", "Remove a user before adding another.")
                trusted.add(user.id)
            else:
                trusted.discard(user.id)
            await self.save(interaction.guild_id, "antinuke", replace(old, trusted=tuple(sorted(trusted))))
        await self.reply(interaction, "Anti-nuke trust updated",
                         f"User {user.id} {'is now explicitly trusted' if add else 'was removed from the trust list'}. "
                         "Owner exemptions cannot be removed.")

    @antinuke.command(name="trust", description="Exempt a specific trusted member or bot from anti-nuke")
    async def nuke_trust(self, interaction: discord.Interaction, user: discord.User):
        await self.change_trust(interaction, user, True)

    @antinuke.command(name="untrust", description="Remove a member or bot from the anti-nuke trust list")
    async def nuke_untrust(self, interaction: discord.Interaction, user: discord.User):
        await self.change_trust(interaction, user, False)

    async def incident(self, guild, module, settings, details, notify=True):
        log.warning("Rockstar %s guild=%s: %s", module, guild.id, details)
        # A database issue must not prevent an alert or protective action.
        try:
            await self.store.incident(guild.id, module, details)
        except Exception:
            log.exception("Could not persist protection incident")
        if not notify:
            return
        channel = guild.get_channel(settings.channel_id)
        if channel is not None:
            try:
                await channel.send(embed=self.card(module.title() + " alert", details[:4000]),
                                   allowed_mentions=discord.AllowedMentions.none())
                return
            except discord.HTTPException:
                log.warning("Protection alert channel unavailable for guild %s", guild.id)
        try:
            owner = guild.owner or await guild.fetch_member(guild.owner_id)
            await owner.send(embed=self.card(module.title() + " alert", details[:4000]),
                             allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            log.warning("Could not DM guild owner for protection alert in guild %s", guild.id)

    async def timeout_join(self, guild, user_id, settings):
        if self.immune(guild, user_id):
            return None
        member = guild.get_member(user_id)
        if member is None or member.bot:
            return None
        if settings.age_hours and (discord.utils.utcnow() - member.created_at).total_seconds() >= settings.age_hours * 3600:
            return None
        me = guild.me
        if me is None or not me.guild_permissions.moderate_members or member.top_role >= me.top_role or member.guild_permissions.administrator:
            return f"{user_id}: could not timeout (permissions/hierarchy)"
        until = discord.utils.utcnow() + RAID_TIMEOUT
        if member.timed_out_until is not None and member.timed_out_until >= until:
            return f"{user_id}: longer timeout already active"
        try:
            await member.timeout(until, reason="Rockstar anti-raid: recent join burst")
            return f"{user_id}: timed out for 10m"
        except discord.HTTPException:
            return f"{user_id}: timeout failed (Discord API)"

    @commands.Cog.listener()
    async def on_member_join(self, member):
        guild = member.guild
        settings = self.setting(guild.id, "antiraid")
        if not settings.enabled or member.bot or self.immune(guild, member.id):
            return
        now = time.monotonic()
        active = self.raid_until.get(guild.id, 0) > now
        if active:
            targets = [member.id]
        else:
            count, targets = self.joins.add(guild.id, now, member.id, settings.window)
            if count < settings.threshold:
                return
            self.joins.clear(guild.id)
            self.raid_until[guild.id] = now + RAID_DURATION
        # The triggering batch is handled before subsequent arrivals.
        async with self.guards[guild.id % len(self.guards)]:
            if self.setting(guild.id, "antiraid") != settings:
                return
            summary = (f"Raid burst: {len(targets)} distinct joins in {settings.window}s. "
                       f"{'Time-limited quarantine' if settings.enforce else 'Alert-only mode'} for the 5-minute response window.")
            if not settings.enforce:
                if not active:
                    await self.incident(guild, "antiraid", settings, summary)
                return
            outcomes = []
            for uid in targets:
                if self.setting(guild.id, "antiraid") != settings:
                    break
                result = await self.timeout_join(guild, uid, settings)
                if result:
                    outcomes.append(result)
            if not active:
                await self.incident(guild, "antiraid", settings,
                                    summary + "\n" + ("\n".join(outcomes) or "No eligible members to timeout."))
            elif outcomes:
                await self.incident(guild, "antiraid", settings, "\n".join(outcomes), notify=False)

    async def strip_roles(self, guild, actor_id, settings):
        try:
            # Fetch current roles, not a stale audit-log member.
            member = await guild.fetch_member(actor_id)
        except discord.HTTPException:
            return "Could not fetch actor; no containment performed."
        if self.immune(guild, actor_id, self.setting(guild.id, "antinuke")):
            return "Actor is exempt; no containment performed."
        me = guild.me
        if me is None or not me.guild_permissions.manage_roles or member.top_role >= me.top_role:
            return "Unable to contain actor: Rockstar lacks permission or role hierarchy."
        roles = [role for role in member.roles if dangerous(role.permissions)]
        removable = [role for role in roles if not role.is_default() and not role.managed and role < me.top_role]
        removed, failed = [], []
        for role in removable:
            if self.setting(guild.id, "antinuke") != settings:
                break
            try:
                await member.remove_roles(role, reason="Rockstar anti-nuke: destructive audit-log burst")
                removed.append(str(role.id))
            except discord.HTTPException:
                failed.append(str(role.id))
        blocked = [str(role.id) for role in roles if role not in removable] + failed
        return (f"Removed dangerous role IDs: {', '.join(removed) or 'none'}."
                + (f" Unremovable/failed dangerous roles: {', '.join(blocked)}." if blocked else "")
                + " Review remaining channel permissions and restore roles manually only after verifying the actor.")

    @commands.Cog.listener()
    async def on_audit_log_entry_create(self, entry):
        guild, actor_id = entry.guild, entry.user_id
        settings = self.setting(guild.id, "antinuke")
        if not settings.enabled or actor_id is None or self.immune(guild, actor_id, settings):
            return
        now = time.monotonic()
        # Discard stale/replayed audit events and deduplicate gateway reconnects.
        if abs((discord.utils.utcnow() - entry.created_at).total_seconds()) > settings.window + 15:
            return
        if entry.id in self.seen_audits:
            return
        self.seen_audits[entry.id] = now
        while len(self.seen_audits) > 5000:
            self.seen_audits.popitem(last=False)
        weight = audit_weight(entry, settings.threshold)
        if not weight:
            return
        await self.observe_action(guild, actor_id, entry.id, entry.action.name, weight, settings, now)

    @commands.Cog.listener()
    async def on_rockstar_protected_action(self, guild, actor_id, interaction_id, action):
        # A successful Rockstar moderation command is attributed to its invoker.
        # The corresponding Discord audit event is attributed to Rockstar and ignored.
        settings = self.setting(guild.id, "antinuke")
        if not settings.enabled or self.immune(guild, actor_id, settings):
            return
        await self.observe_action(guild, actor_id, interaction_id, action, 1, settings, time.monotonic())

    async def observe_action(self, guild, actor_id, event_id, action, weight, settings, now):
        key = (guild.id, actor_id)
        count, _ = self.actions.add(key, now, event_id, settings.window, weight)
        if count < settings.threshold:
            return
        self.actions.clear(key)
        # Avoid duplicate role modifications; sustained attacks are rechecked.
        if now - self.attempted.get(key, -NUKE_COOLDOWN) < NUKE_COOLDOWN:
            return
        self.attempted[key] = now
        self.attempted.move_to_end(key)
        while len(self.attempted) > 2000:
            self.attempted.popitem(last=False)
        async with self.guards[guild.id % len(self.guards)]:
            if self.setting(guild.id, "antinuke") != settings:
                return
            if settings.enforce:
                outcome = await self.strip_roles(guild, actor_id, settings)
            else:
                outcome = "Alert-only mode; no roles removed."
            await self.incident(guild, "antinuke", settings,
                                f"Actor ID {actor_id}: {count} suspicious actions in {settings.window}s. "
                                f"Latest: {action}. {outcome}")


async def setup(bot):
    await bot.add_cog(Protection(bot))
