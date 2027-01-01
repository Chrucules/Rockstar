import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord

from bot import Rockstar
from cogs.economy import Economy
from cogs.help import catalog
from utils.database import EconomyError
from utils.dm_commands import DM_COMMANDS, DmAccounts, configure_dm_commands


def guild(guild_id, user_id=7):
    return SimpleNamespace(
        id=guild_id, name=f"Server {guild_id}", unavailable=False,
        get_member=lambda who: object() if who == user_id else None,
        fetch_member=AsyncMock(),
    )


def interaction(guild_id=None, user_id=7):
    return SimpleNamespace(guild_id=guild_id, id=42, user=SimpleNamespace(id=user_id),
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()))


class DmTests(unittest.IsolatedAsyncioTestCase):
    async def test_registration_and_help(self):
        bot = Rockstar()
        self.addAsyncCleanup(bot.close)
        economy=Economy(bot)
        for command in economy.get_app_commands():
            bot.tree.add_command(command)
        @discord.app_commands.command(name="ban")
        async def ban(i: discord.Interaction):
            pass
        bot.tree.add_command(ban)
        configure_dm_commands(bot.tree)
        for command in bot.tree.get_commands():
            self.assertEqual(command.to_dict(bot.tree)["contexts"],
                             [0,1] if command.name in DM_COMMANDS else [0])
            self.assertEqual(command.guild_only, command.name not in DM_COMMANDS)
        fake=SimpleNamespace(cogs={"Economy":economy}, get_cog=lambda name: economy if name=="Economy" else None)
        names={n for _,commands in catalog(fake,False,dm=True).values() for n,_ in commands}
        self.assertIn("balance",names)
        self.assertNotIn("pay",names)

    async def test_account_scope_and_membership(self):
        a,b=guild(11),guild(22)
        bot=SimpleNamespace(guilds=[a,b],get_guild={11:a,22:b}.get)
        accounts=DmAccounts(bot)
        i=interaction()
        with self.assertRaisesRegex(EconomyError,"server_id"):
            await accounts.resolve(i)
        await accounts.select(7,"11")
        self.assertEqual(await accounts.resolve(i),11)
        self.assertEqual(await accounts.resolve(interaction(22)),22)
        with self.assertRaises(EconomyError):
            await accounts.resolve(interaction(user_id=8))
        a.fetch_member.side_effect=discord.NotFound(Mock(status=404,reason="Not Found"),"not a member")
        with self.assertRaisesRegex(EconomyError,"current member"):
            await accounts.resolve(i)
        with self.assertRaises(EconomyError):
            await accounts.select(7,"999")

    async def test_dm_reward_uses_existing_server_wallet_and_cooldown(self):
        a=guild(11)
        bot=SimpleNamespace(guilds=[a],get_guild={11:a}.get)
        cog=Economy(bot)
        cog.db.reward=AsyncMock()
        i=interaction()
        await cog.daily.callback(cog,i)
        cog.db.reward.assert_awaited_once_with(11,7,"42","daily",1000,86400)
        self.assertIn("Server 11",i.followup.send.call_args.kwargs["embed"].description)
        a.fetch_member.side_effect=discord.NotFound(Mock(status=404,reason="Not Found"),"not a member")
        cog.db.reward.reset_mock()
        await cog.daily.callback(cog,interaction())
        cog.db.reward.assert_not_awaited()
