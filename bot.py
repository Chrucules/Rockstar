import discord
from discord.ext import commands
from pathlib import Path
import logging
import time
from collections import deque

import config
from config import TOKEN


intents = discord.Intents.all()


class RockstarTree(discord.app_commands.CommandTree):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # The owner can always re-enable the bot.
        if interaction.user.id == config.OWNER_ID or config.BOT_ENABLED:
            return True
        await interaction.response.send_message(
            "⭐ Rockstar is currently disabled.", ephemeral=True
        )
        return False

    async def on_error(self, interaction, error):
        # Store only small, non-sensitive metadata for owner diagnostics.
        command = interaction.command
        name = getattr(command, "qualified_name", "unknown")
        actual = getattr(error, "original", error)
        self.client.recent_command_errors.append(
            (interaction.guild_id, int(time.time()), name, type(actual).__name__)
        )
        if isinstance(error, discord.app_commands.CheckFailure):
            message = "You do not have permission to use this command."
        elif isinstance(error, discord.app_commands.CommandOnCooldown):
            message = f"Command on cooldown. Try again in {error.retry_after:.0f} seconds."
        else:
            message = "Rockstar encountered a command error. Please try again."
            logging.getLogger(__name__).error(
                "Application command %s failed: %s", name, type(actual).__name__,
                exc_info=(type(actual), actual, actual.__traceback__)
            )
        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except discord.HTTPException:
            logging.getLogger(__name__).warning("Unable to send command error response")


class Rockstar(commands.Bot):

    def __init__(self):
        super().__init__(
            command_prefix="!",
            intents=intents,
            tree_cls=RockstarTree,
        )
        self.recent_command_errors = deque(maxlen=50)

    async def setup_hook(self):

        filenames = sorted(p.name for p in (Path(__file__).resolve().parent / "cogs").glob("*.py") if p.name != "__init__.py")
        if "economy.py" in filenames:
            filenames.remove("economy.py")
            filenames.insert(0, "economy.py")
        for filename in filenames:
            try:
                await self.load_extension(f"cogs.{filename[:-3]}")
                print(f"Loaded {filename}")
            except Exception as exc:
                raise RuntimeError(f"Extension failed: {filename}; command sync aborted") from exc

        if config.TEST_GUILD_ID is not None:
            guild = discord.Object(id=config.TEST_GUILD_ID)
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            print(f"Synced {len(synced)} commands to the staging guild")
        else:
            synced = await self.tree.sync()
            print(f"Synced {len(synced)} commands globally")
        registered_names = {command.name for command in synced}
        music = next((command for command in synced if command.name == "music"), None)
        music_options = {option.name for option in getattr(music, "options", [])}
        if "youtubetest" in registered_names:
            print("Discord confirmed /youtubetest in synced command list", flush=True)
        if "youtubetest" in music_options:
            print("Discord confirmed /music youtubetest in synced music group", flush=True)


bot = Rockstar()


@bot.event
async def on_ready():

    print("--------------------------------")
    print(f"⭐ Rockstar online as {bot.user}")
    print("--------------------------------")


if __name__=="__main__":
    if not TOKEN or not TOKEN.strip():
        raise RuntimeError("DISCORD_TOKEN is required; set it in the deployment environment.")
    bot.run(TOKEN.strip())
