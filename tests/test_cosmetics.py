"""Offline safety checks for cosmetic role eligibility."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock
import discord

from cogs.cosmetics import check_role
from utils.database import EconomyError

class CosmeticRoleTests(unittest.TestCase):
    def setUp(self):
        self.role=Mock()
        self.role.is_default.return_value=False
        self.role.managed=False
        self.role.permissions=discord.Permissions.none()
        self.top=Mock()
        self.guild=SimpleNamespace(
            me=SimpleNamespace(guild_permissions=discord.Permissions(manage_roles=True),top_role=SimpleNamespace()),
            channels=[])
        # Comparison is the only relevant part of role position here.
        class Top:
            def __gt__(self, other):
                return True
        self.guild.me.top_role=Top()

    def test_plain_display_role(self):
        check_role(self.guild,self.role)

    def test_administrator_role_rejected(self):
        self.role.permissions=discord.Permissions(administrator=True)
        with self.assertRaises(EconomyError):
            check_role(self.guild,self.role)

    def test_channel_override_rejected(self):
        channel=Mock()
        channel.overwrites_for.return_value=discord.PermissionOverwrite(view_channel=True)
        self.guild.channels=[channel]
        with self.assertRaises(EconomyError):
            check_role(self.guild,self.role)

    def test_managed_role_rejected(self):
        self.role.managed=True
        with self.assertRaises(EconomyError):
            check_role(self.guild,self.role)
