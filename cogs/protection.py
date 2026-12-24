"""Always-on protection for Rockstar's designated server; no user-facing commands."""
import asyncio
import logging
import time
from collections import OrderedDict
from dataclasses import replace
from datetime import timedelta

import discord
from discord.ext import commands

import config
from utils.embeds import branded_embed
from utils.protection import ProtectionStore, Windows, audit_weight, dangerous, defaults

log = logging.getLogger(__name__)
RAID_DURATION = 300
RAID_TIMEOUT = timedelta(minutes=10)
NUKE_COOLDOWN = 20


class Protection(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.store = None
        self.settings = {}
        self.joins = Windows()
        self.actions = Windows()
        self.raid_until = {}
        self.attempted = OrderedDict()
        self.seen_audits = OrderedDict()
        self.target_guild_id = config.PROTECTION_GUILD_ID
        self.binding_guard = asyncio.Lock()
        # Serialize responses per guild, without accumulating an unlimited lock dictionary.
        self.guards = [asyncio.Lock() for _ in range(32)]

    async def cog_load(self):
        self.store = ProtectionStore(self.bot.get_cog("Economy").db.pool)
        self.settings = await self.store.initialize()
        if self.target_guild_id is None:
            self.target_guild_id = await self.store.bound_guild(config.JOIN_CHANNEL_ID)

    async def bind_target(self, guild):
        """Pin the configured welcome channel's server, even if it is later deleted."""
        if self.target_guild_id is not None:
            return self.target_guild_id == guild.id
        if guild.get_channel(config.JOIN_CHANNEL_ID) is None:
            return False
        async with self.binding_guard:
            if self.target_guild_id is None:
                try:
                    self.target_guild_id = await self.store.bind_guild(config.JOIN_CHANNEL_ID, guild.id)
                except Exception:
                    log.exception("Could not persist security server binding; using verified guild for this process")
                    self.target_guild_id = guild.id
                log.info("Rockstar automatic anti-raid and anti-nuke bound to guild %s", self.target_guild_id)
        return self.target_guild_id == guild.id

    @commands.Cog.listener()
    async def on_ready(self):
        if self.target_guild_id is None:
            for guild in self.bot.guilds:
                if await self.bind_target(guild):
                    break
        guild = self.bot.get_guild(self.target_guild_id) if self.target_guild_id else None
        if guild is None:
            log.warning("Automatic security has no available target guild; check configured welcome channel or ROCKSTAR_PROTECTION_GUILD_ID")
            return
        print(f"Rockstar automatic anti-raid and anti-nuke active for guild {guild.id}")
        me = guild.me
        if me is None:
            log.warning("Security guild %s: Rockstar member cache unavailable", guild.id)
            return
        perms = me.guild_permissions
        missing = [p for p in ("view_audit_log", "manage_roles", "moderate_members") if not getattr(perms,p)]
        if missing:
            log.warning("Security guild %s: missing permissions %s", guild.id, ", ".join(missing))

    def setting(self, guild_id, module):
        old = self.settings.get((guild_id, module), defaults(module))
        # Commands can no longer change enablement. The designated guild is
        # always protected; saved thresholds, trust and alert destinations remain.
        if self.target_guild_id != guild_id:
            return replace(old, enabled=False)
        return replace(old, enabled=True, enforce=True,
                       channel_id=config.PROTECTION_LOG_CHANNEL_ID or old.channel_id)

    def immune(self, guild, user_id, settings=None):
        return (user_id in {config.OWNER_ID, guild.owner_id, self.bot.user.id}
                or settings is not None and user_id in settings.trusted)

    def card(self, title, description):
        return branded_embed(title=title, description=description, section="Security")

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
        if not await self.bind_target(guild):
            return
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
        if not await self.bind_target(guild):
            return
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
        if not await self.bind_target(guild):
            return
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
