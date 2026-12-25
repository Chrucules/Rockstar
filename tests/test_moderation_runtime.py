import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock,patch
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
