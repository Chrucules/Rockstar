import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock,MagicMock,patch
import config
import discord
from utils.permissions import can_target
from cogs import welcome

class ModerationRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def test_ragebait_nickname_scramble(self):
        from cogs.moderation import Moderation
        for nickname in ("Rockstar", "x", "aaaa", "?"*32, "a"*32, "Test name", "🙂", "asdfghjklasdfg"):
            for _ in range(10):
                scrambled=Moderation.scramble_nickname(nickname)
                self.assertNotEqual(scrambled,nickname)
                self.assertRegex(scrambled,r"^[asdfghjkl]{14}$")

    def test_owner_and_role_hierarchy(self):
        guild=SimpleNamespace(owner_id=1,me=SimpleNamespace(top_role=100))
        moderator=SimpleNamespace(id=10,top_role=50,guild=guild)
        target=lambda uid,rank:SimpleNamespace(id=uid,top_role=rank,guild=guild)
        self.assertFalse(can_target(moderator,target(config.OWNER_ID,1))[0])
        self.assertFalse(can_target(moderator,target(1,1))[0])
        self.assertFalse(can_target(moderator,target(10,1))[0])
        self.assertFalse(can_target(moderator,target(20,50))[0])
        self.assertTrue(can_target(moderator,target(20,49))[0])
        moderator.top_role=200
        self.assertFalse(can_target(moderator,target(20,100))[0])

    def test_configurable_welcome_channel_default_and_invalid(self):
        with patch.dict(os.environ,{},clear=True):
            self.assertEqual(config.discord_id("ROCKSTAR_JOIN_CHANNEL_ID",123),123)
            self.assertIsNone(config.discord_id("ROCKSTAR_TEST_GUILD_ID"))
        with patch.dict(os.environ,{"ROCKSTAR_JOIN_CHANNEL_ID":"456"}):
            self.assertEqual(config.discord_id("ROCKSTAR_JOIN_CHANNEL_ID",123),456)
        with patch.dict(os.environ,{"ROCKSTAR_JOIN_CHANNEL_ID":"invalid"}):
            with self.assertRaisesRegex(RuntimeError,"ROCKSTAR_JOIN_CHANNEL_ID"):
                config.discord_id("ROCKSTAR_JOIN_CHANNEL_ID",123)

    async def test_welcome_and_leave_embed_only_matching_guild(self):
        guild=SimpleNamespace(id=1,name="Test guild",member_count=10)
        channel=SimpleNamespace(guild=guild,send=AsyncMock())
        cog=welcome.Welcome(SimpleNamespace(get_channel=lambda _:channel))
        member=SimpleNamespace(mention="<@22>",guild=guild,display_avatar=SimpleNamespace(url="https://example.invalid/avatar.png"))
        await cog.on_member_join(member)
        await cog.on_member_remove(member)
        self.assertEqual(channel.send.await_count,2)
        embeds=[call.kwargs["embed"] for call in channel.send.await_args_list]
        self.assertEqual([embed.title for embed in embeds],[config.JOIN_TITLE,config.LEAVE_TITLE])
        self.assertIn("<@22>",embeds[0].description)
        self.assertEqual(embeds[0].image.url,config.JOIN_GIF)
        member.guild=SimpleNamespace(id=2)
        await cog.on_member_join(member)
        await cog.on_member_remove(member)
        self.assertEqual(channel.send.await_count,2)

    def test_role_partial_matching_and_permissions(self):
        from cogs.moderation import Moderation

        class Role:
            def __init__(self, role_id, name, rank, managed=False, default=False, perms=0):
                self.id, self.name, self.rank = role_id, name, rank
                self.managed, self.default = managed, default
                self.permissions = SimpleNamespace(value=perms)

            def is_default(self):
                return self.default

            def __ge__(self, other):
                return self.rank >= other.rank

        roles = [
            Role(1, "@everyone", 0, default=True),
            Role(2, "Community Moderator", 2),
            Role(3, "Chat Moderator", 3),
            Role(4, "Members", 1),
            Role(5, "High role", 9),
            Role(6, "Integration", 1, managed=True),
            Role(7, "Privileged", 1, perms=16),
        ]
        perms = SimpleNamespace(manage_roles=True, administrator=False, value=15)
        moderator = SimpleNamespace(id=10, top_role=Role(99, "Moderator", 5), guild_permissions=perms)
        guild = SimpleNamespace(
            owner_id=20, roles=roles,
            get_role=lambda rid: next((r for r in roles if r.id == rid), None),
            me=SimpleNamespace(top_role=Role(98, "Bot", 8), guild_permissions=perms),
        )
        self.assertIs(Moderation.resolve_role(guild, "COMM")[0], roles[1])
        self.assertIs(Moderation.resolve_role(guild, "2")[0], roles[1])
        self.assertIs(Moderation.resolve_role(guild, "members")[0], roles[3])
        self.assertIsNone(Moderation.resolve_role(guild, "mod")[0])
        self.assertIsNone(Moderation.resolve_role(guild, "missing")[0])
        self.assertIsNone(Moderation.role_error(guild, moderator, roles[3]))
        for role in (roles[0], roles[4], roles[5], roles[6]):
            self.assertIsNotNone(Moderation.role_error(guild, moderator, role))
        self.assertIsNone(Moderation.role_error(guild, moderator, roles[6], removing=True))
        for role in (roles[0], roles[4], roles[5]):
            self.assertIsNotNone(Moderation.role_error(guild, moderator, role, removing=True))

    async def test_removerole_only_removes_lower_roles_from_lower_members(self):
        from cogs.moderation import Moderation

        class Role:
            def __init__(self, id, name, rank, *, managed=False, default=False):
                self.id,self.name,self.rank=id,name,rank
                self.managed,self.default=managed,default
                self.permissions=discord.Permissions(ban_members=True)
                self.mention=f"<@&{id}>"
            def is_default(self):
                return self.default
            def __ge__(self, other):
                return self.rank>=other

        low=Role(21,"Trusted Member",1)
        equal=Role(22,"Same Rank",5)
        high=Role(23,"High Rank",9)
        managed=Role(24,"Integration",2,managed=True)
        everyone=Role(25,"@everyone",0,default=True)
        roles=[low,equal,high,managed,everyone]
        perms=discord.Permissions(manage_roles=True)
        guild=SimpleNamespace(id=1,owner_id=90,roles=roles,
            me=SimpleNamespace(top_role=8,guild_permissions=perms),
            get_role=lambda rid:next((r for r in roles if r.id==rid),None))
        moderator=MagicMock(spec=discord.Member)
        moderator.id=10
        moderator.top_role=5
        moderator.guild=guild
        moderator.guild_permissions=perms
        user=SimpleNamespace(id=20,top_role=2,guild=guild,mention="<@20>",roles=[low],
                             remove_roles=AsyncMock(),add_roles=AsyncMock())
        cog=Moderation(SimpleNamespace())
        def interaction():
            return SimpleNamespace(guild=guild,user=moderator,response=SimpleNamespace(send_message=AsyncMock()))
        self.assertTrue(cog.removerole.default_permissions.manage_roles)
        allowed=interaction()
        await cog.removerole.callback(cog,allowed,user,"trusted")
        user.remove_roles.assert_awaited_once()
        self.assertIs(user.remove_roles.await_args.args[0],low)
        self.assertIn("/removerole",user.remove_roles.await_args.kwargs["reason"])
        self.assertIn("Removed",allowed.response.send_message.call_args.kwargs["embed"].description)
        self.assertEqual([choice.value for choice in cog.role_choices(allowed,"",removing=True)],[str(low.id)])
        user.remove_roles.reset_mock()

        # A role not held by the member must never be granted, even when valid.
        user.roles=[]
        missing=interaction()
        await cog.removerole.callback(cog,missing,user,"trusted")
        self.assertIn("does not have",missing.response.send_message.call_args.kwargs["embed"].description)
        user.roles=[low,equal,high,managed,everyone]
        for role in (equal,high,managed,everyone):
            denied=interaction()
            await cog.removerole.callback(cog,denied,user,str(role.id))
            self.assertTrue(denied.response.send_message.call_args.kwargs["ephemeral"])
        for rank in (5,6,8,9):
            user.top_role=rank
            await cog.removerole.callback(cog,interaction(),user,"trusted")
        user.top_role=2
        for protected in (guild.owner_id,config.OWNER_ID,moderator.id):
            user.id=protected
            await cog.removerole.callback(cog,interaction(),user,"trusted")
        user.id=20
        moderator.guild_permissions=discord.Permissions.none()
        await cog.removerole.callback(cog,interaction(),user,"trusted")
        moderator.guild_permissions=perms
        guild.me.guild_permissions=discord.Permissions.none()
        await cog.removerole.callback(cog,interaction(),user,"trusted")
        user.remove_roles.assert_not_awaited()
        user.add_roles.assert_not_awaited()

        guild.me.guild_permissions=perms
        user.remove_roles.side_effect=discord.Forbidden(SimpleNamespace(status=403,reason="Forbidden"),"test")
        refused=interaction()
        await cog.removerole.callback(cog,refused,user,"trusted")
        self.assertIn("Discord denied",refused.response.send_message.call_args.kwargs["embed"].description)

        # The existing /role command must still toggle ordinary roles.
        user.remove_roles.reset_mock(side_effect=True)
        low.permissions=discord.Permissions.none()
        user.roles=[]
        await cog.role.callback(cog,interaction(),user,"trusted")
        user.add_roles.assert_awaited_once()
        user.roles=[low]
        await cog.role.callback(cog,interaction(),user,"trusted")
        user.remove_roles.assert_awaited_once()

    async def test_hidden_phrase_filter(self):
        from cogs.moderation import Moderation

        cog = Moderation(SimpleNamespace())
        for text in ("lily", "LILY!", "Hello Lily.", "at ease", "AT   EASE!", "Please, at ease."):
            self.assertTrue(cog.blocked_phrase(text), text)
        for text in ("lilyflower", "breat ease", "at easel", "hello", ""):
            self.assertFalse(cog.blocked_phrase(text), text)

        guild = SimpleNamespace(id=101)
        channel = SimpleNamespace(id=102)
        author = SimpleNamespace(id=103, bot=False)
        def message(content, **kwargs):
            return SimpleNamespace(content=content, guild=kwargs.get("guild", guild),
                channel=channel, author=kwargs.get("author", author), delete=AsyncMock())

        blocked = message("Hey Lily!")
        await cog.on_message(blocked)
        blocked.delete.assert_awaited_once()
        await cog.on_message_delete(blocked)
        self.assertFalse(cog.deleted_messages)

        normal = message("hello")
        await cog.on_message(normal)
        normal.delete.assert_not_awaited()
        await cog.on_message_delete(normal)
        self.assertTrue(cog.deleted_messages)

        edited = message("At Ease")
        await cog.on_message_edit(normal, edited)
        edited.delete.assert_awaited_once()
        self.assertFalse(cog.edited_messages)

        for excluded in (message("lily", guild=None), message("lily", author=SimpleNamespace(bot=True))):
            await cog.on_message(excluded)
            excluded.delete.assert_not_awaited()
