"""Explicit bot-DM command policy and verified guild selection for account actions."""
from collections import OrderedDict

import discord

from utils.database import EconomyError


DM_COMMANDS = frozenset({
    "help", "ping", "avatar", "banner", "userinfo", "id",
    "8ball", "wouldyourrather", "truthordare", "ship", "guessnumber", "meme",
    "shop", "iteminfo", "bot", "eval",
    "balance", "deposit", "withdraw", "daily", "weekly",
    "work", "beg", "transactionhistory", "claimpayouts",
})


def configure_dm_commands(tree):
    # Only audited commands appear in the bot's own DM, not in other DMs.
    for command in tree.get_commands():
        enabled = command.name in DM_COMMANDS
        command.guild_only = not enabled
        command.allowed_contexts = discord.app_commands.AppCommandContext(
            guild=True, dm_channel=enabled, private_channel=False
        )


class DmAccounts:
    def __init__(self, bot):
        self.bot = bot
        self.selected = OrderedDict()

    def mutual(self, user_id):
        return [guild for guild in self.bot.guilds if guild.get_member(user_id) is not None]

    async def verify(self, guild, user_id):
        if guild is None or guild.unavailable:
            raise EconomyError("That server is unavailable. Choose a shared server with /balance server_id.")
        try:
            await guild.fetch_member(user_id)
        except discord.NotFound:
            raise EconomyError("You must be a current member of that server. Use /balance server_id to choose another.") from None
        except discord.HTTPException:
            raise EconomyError("I couldn't verify your server membership. Try again later.") from None
        return guild

    async def select(self, user_id, server_id):
        if not server_id.isascii() or not server_id.isdecimal() or len(server_id) > 20 or not 0 < int(server_id) < 2**64:
            raise EconomyError("Enter a valid numeric server ID.")
        guild = await self.verify(self.bot.get_guild(int(server_id)), user_id)
        self.selected[user_id] = guild.id
        self.selected.move_to_end(user_id)
        if len(self.selected) > 10000:
            self.selected.popitem(last=False)
        return guild

    async def resolve(self, interaction):
        # Never override the actual server for an in-server command.
        if interaction.guild_id is not None:
            return interaction.guild_id
        user_id = interaction.user.id
        selected = self.selected.get(user_id)
        if selected is not None:
            guild = await self.verify(self.bot.get_guild(selected), user_id)
        else:
            shared = self.mutual(user_id)
            if len(shared) != 1:
                if not shared:
                    raise EconomyError("Join a server with Rockstar before using economy commands in DMs.")
                choices = "\n".join(
                    f"{discord.utils.escape_markdown(discord.utils.escape_mentions(g.name))} — `{g.id}`"
                    for g in shared[:10]
                )
                raise EconomyError("Select your server with /balance server_id first:\n" + choices)
            guild = await self.verify(shared[0], user_id)
        return guild.id
