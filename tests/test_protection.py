import unittest
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import discord

import config
from cogs.protection import Protection
from utils.protection import Windows, audit_weight, defaults


class WindowTests(unittest.TestCase):
    def test_unique_events_window_and_isolation(self):
        w = Windows(max_keys=2)
        self.assertEqual(w.add((1, 4), 10, 11, 15)[0], 1)
        self.assertEqual(w.add((1, 4), 11, 11, 15)[0], 1)
        self.assertEqual(w.add((1, 4), 12, 12, 15)[0], 2)
        self.assertEqual(w.add((2, 4), 12, 12, 15)[0], 1)
        self.assertEqual(w.add((1, 5), 12, 13, 15)[0], 1)
        self.assertEqual(len(w.events), 2)
        self.assertEqual(w.add((1, 4), 40, 14, 15)[0], 1)
        w.clear_guild(1)
        self.assertFalse(any(k[0] == 1 for k in w.events))

    def test_audit_weights(self):
        e = NS(action=discord.AuditLogAction.channel_delete)
        self.assertEqual(audit_weight(e, 3), 1)
        e.action = discord.AuditLogAction.message_pin
        self.assertEqual(audit_weight(e, 3), 0)
        e.action = discord.AuditLogAction.role_update
        e.before = NS(permissions=discord.Permissions.none())
        e.after = NS(permissions=discord.Permissions(administrator=True))
        self.assertEqual(audit_weight(e, 3), 1)
        e.after.permissions = discord.Permissions(send_messages=True)
        self.assertEqual(audit_weight(e, 3), 0)
        e.action = discord.AuditLogAction.member_role_update
        e.before = NS(roles=[])
        e.after = NS(roles=[NS(id=8)])
        e.guild = NS(get_role=lambda _: NS(permissions=discord.Permissions(manage_roles=True)))
        self.assertEqual(audit_weight(e, 3), 1)
        e.action = discord.AuditLogAction.member_prune
        e.extra = NS(members_removed=10)
        self.assertEqual(audit_weight(e, 3), 3)


class ProtectionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cog = Protection(NS(user=NS(id=99)))
        self.cog.target_guild_id = 1
        self.cog.store = NS(save=AsyncMock(), recent=AsyncMock(return_value=[]), incident=AsyncMock())
        self.guild = NS(id=1, owner_id=100, me=NS(
            guild_permissions=discord.Permissions(manage_roles=True, moderate_members=True),
            top_role=10), get_member=Mock())
        self.cog.incident = AsyncMock()

    def member(self, uid, age=1, **kwargs):
        values = dict(id=uid, guild=self.guild, bot=False,
                      created_at=discord.utils.utcnow()-timedelta(hours=age),
                      top_role=1, guild_permissions=discord.Permissions.none(),
                      timed_out_until=None, timeout=AsyncMock())
        values.update(kwargs)
        return NS(**values)

    def audit(self, eid, uid, action=discord.AuditLogAction.channel_delete):
        return NS(id=eid, user_id=uid, guild=self.guild, action=action,
                  created_at=discord.utils.utcnow())

    async def test_only_designated_guild_is_protected(self):
        self.cog.strip_roles = AsyncMock()
        self.cog.target_guild_id = 2
        self.cog.settings[1, "antinuke"] = replace(defaults("antinuke"), enabled=True)
        for i in range(10):
            await self.cog.on_audit_log_entry_create(self.audit(i, 200))
        self.cog.strip_roles.assert_not_awaited()
        self.assertFalse(self.cog.setting(1, "antinuke").enabled)
        self.assertTrue(self.cog.setting(2, "antinuke").enabled)
        self.assertTrue(self.cog.setting(2, "antiraid").enabled)
        self.assertEqual(self.cog.get_app_commands(), [])

    async def test_automatically_binds_welcome_guild_and_reloads_binding(self):
        self.cog.target_guild_id = None
        self.guild.get_channel = Mock(return_value=None)
        self.cog.store.bind_guild = AsyncMock(return_value=1)
        self.assertFalse(await self.cog.bind_target(self.guild))
        self.cog.store.bind_guild.assert_not_awaited()
        self.guild.get_channel.return_value = NS(id=config.JOIN_CHANNEL_ID)
        self.assertTrue(await self.cog.bind_target(self.guild))
        self.cog.store.bind_guild.assert_awaited_once_with(config.JOIN_CHANNEL_ID, 1)
        self.guild.get_channel.return_value = None
        self.assertTrue(await self.cog.bind_target(self.guild))
        self.assertFalse(await self.cog.bind_target(NS(id=2)))
        self.assertTrue(self.cog.setting(1, "antiraid").enabled)

        store = NS(initialize=AsyncMock(return_value={}), bound_guild=AsyncMock(return_value=1))
        self.cog.bot.get_cog = Mock(return_value=NS(db=NS(pool=None)))
        self.cog.target_guild_id = None
        with patch.dict(self.cog.cog_load.__func__.__globals__, {"ProtectionStore": Mock(return_value=store)}):
            await self.cog.cog_load()
        self.assertEqual(self.cog.target_guild_id,1)
        self.assertTrue(self.cog.setting(1,"antinuke").enabled)

    async def test_join_burst_times_out_only_eligible_and_active_arrivals(self):
        s = replace(defaults("antiraid"), enabled=True)
        self.cog.settings[1, "antiraid"] = s
        members = {m.id:m for m in [self.member(1), self.member(2, age=48),
                   self.member(3), self.member(4), self.member(5), self.member(6)]}
        self.guild.get_member.side_effect = members.get
        for m in list(members.values())[:4]:
            await self.cog.on_member_join(m)
        self.cog.incident.assert_not_awaited()
        await self.cog.on_member_join(members[5])
        self.assertGreater(self.cog.raid_until[1], 0)
        for uid in [1, 3, 4, 5]:
            members[uid].timeout.assert_awaited_once()
        members[2].timeout.assert_not_awaited()
        await self.cog.on_member_join(members[6])
        members[6].timeout.assert_awaited_once()
        self.cog.settings[1, "antiraid"] = replace(s, enabled=False)
        self.assertTrue(self.cog.setting(1, "antiraid").enabled)

    async def test_legacy_disabled_or_alert_only_settings_do_not_disable_protection(self):
        legacy = replace(defaults("antiraid"), enabled=False, enforce=False, channel_id=123, threshold=4)
        self.cog.settings[1, "antiraid"] = legacy
        current = self.cog.setting(1, "antiraid")
        self.assertTrue(current.enabled)
        self.assertTrue(current.enforce)
        self.assertEqual(current.channel_id,123)
        self.assertEqual(current.threshold,4)

    async def test_raid_timeout_respects_permissions_and_longer_timeout(self):
        s = defaults("antiraid")
        for member in [self.member(1, top_role=10),
                       self.member(2, guild_permissions=discord.Permissions(administrator=True)),
                       self.member(3, timed_out_until=discord.utils.utcnow()+timedelta(hours=1))]:
            self.guild.get_member.return_value = member
            self.assertIsNotNone(await self.cog.timeout_join(self.guild, member.id, s))
            member.timeout.assert_not_awaited()

    async def test_nuke_actor_isolation_dedup_exemptions_and_always_on(self):
        s = replace(defaults("antinuke"), enabled=True, trusted=(101,))
        self.cog.settings[1, "antinuke"] = s
        self.cog.strip_roles = AsyncMock(return_value="contained")
        for actor in [self.guild.owner_id, config.OWNER_ID, 99, 101, None]:
            for eid in range(10, 14):
                await self.cog.on_audit_log_entry_create(self.audit(eid, actor))
        self.cog.strip_roles.assert_not_awaited()
        await self.cog.on_audit_log_entry_create(self.audit(21, 201))
        await self.cog.on_audit_log_entry_create(self.audit(21, 201))
        await self.cog.on_audit_log_entry_create(self.audit(22, 202))
        await self.cog.on_audit_log_entry_create(self.audit(23, 201))
        self.cog.strip_roles.assert_not_awaited()
        await self.cog.on_audit_log_entry_create(self.audit(24, 201))
        self.cog.strip_roles.assert_awaited_once_with(self.guild, 201, s)
        self.cog.incident.assert_awaited_once()
        self.cog.settings[1, "antinuke"] = replace(s, enforce=False)
        for eid in range(30,33):
            await self.cog.on_audit_log_entry_create(self.audit(eid, 203))
        self.assertEqual(self.cog.strip_roles.await_count, 2)
        self.assertNotIn("Alert-only", self.cog.incident.call_args.args[-1])

    async def test_rockstar_proxy_actions_share_audit_window(self):
        settings = replace(defaults("antinuke"), enabled=True)
        self.cog.settings[1, "antinuke"] = settings
        self.cog.strip_roles = AsyncMock(return_value="contained")
        await self.cog.on_rockstar_protected_action(self.guild, 200, 1, "Rockstar /ban")
        await self.cog.on_audit_log_entry_create(self.audit(2, 200))
        await self.cog.on_rockstar_protected_action(self.guild, 200, 3, "Rockstar /kick")
        self.cog.strip_roles.assert_awaited_once_with(self.guild, 200, settings)

    async def test_stale_audit_log_event_ignored(self):
        self.cog.settings[1, "antinuke"] = replace(defaults("antinuke"), enabled=True)
        self.cog.strip_roles = AsyncMock()
        for eid in range(3):
            e = self.audit(eid, 201)
            e.created_at -= timedelta(minutes=2)
            await self.cog.on_audit_log_entry_create(e)
        self.cog.strip_roles.assert_not_awaited()

    async def test_remove_dangerous_roles_only_and_report_unmanageable_roles(self):
        class Role:
            def __init__(self, uid, rank, perms, managed=False, default=False):
                self.id, self.rank, self.permissions = uid, rank, perms
                self.managed, self.default = managed, default
            def __lt__(self, other):
                return self.rank < other.rank
            def is_default(self):
                return self.default
        me = Role(90, 10, discord.Permissions(administrator=True))
        self.guild.me.top_role = me
        admin = Role(1, 5, discord.Permissions(administrator=True))
        harmless = Role(2, 1, discord.Permissions(send_messages=True))
        managed = Role(3, 2, discord.Permissions(manage_roles=True), managed=True)
        member = NS(top_role=admin, roles=[admin, harmless, managed], remove_roles=AsyncMock())
        # discord.Role supports >=; mimic the ordering in this fixture.
        Role.__ge__ = lambda self, other: self.rank >= other.rank
        self.guild.fetch_member = AsyncMock(return_value=member)
        s = replace(defaults("antinuke"), enabled=True)
        self.cog.settings[1, "antinuke"] = s
        output = await self.cog.strip_roles(self.guild, 200, s)
        member.remove_roles.assert_awaited_once_with(admin, reason="Rockstar anti-nuke: destructive audit-log burst")
        self.assertIn("Unremovable/failed dangerous roles: 3", output)
        member.top_role = me
        member.remove_roles.reset_mock()
        self.assertIn("hierarchy", await self.cog.strip_roles(self.guild, 200, s))
        member.remove_roles.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
