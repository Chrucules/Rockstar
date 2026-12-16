import discord
from discord.ext import commands
import os
import logging
import time
from collections import deque

import config
from config import TOKEN


intents = discord.Intents.all()


class Rockstar(commands.Bot):

    def __init__(self):
        super().__init__(
            command_prefix="!",
            intents=intents
        )
        self.recent_command_errors=deque(maxlen=50)


    async def setup_hook(self):

        filenames = sorted(f for f in os.listdir("./cogs") if f.endswith(".py") and f != "__init__.py")
        if "economy.py" in filenames:
            filenames.remove("economy.py")
            filenames.insert(0, "economy.py")
        for filename in filenames:
            try:
                await self.load_extension(f"cogs.{filename[:-3]}")
                print(f"Loaded {filename}")
            except Exception as exc:
                raise RuntimeError(f"Extension failed: {filename}; command sync aborted") from exc

        synced = await self.tree.sync()

        print(f"Synced {len(synced)} commands")


bot = Rockstar()


@bot.tree.interaction_check
async def global_command_check(
    interaction: discord.Interaction
):

    # Owner can always use commands
    if interaction.user.id == config.OWNER_ID:
        return True

    if not config.BOT_ENABLED:

        await interaction.response.send_message(
            "⭐ Rockstar is currently disabled.",
            ephemeral=True
        )

        return False

    return True


@bot.tree.error
async def on_app_command_error(interaction, error):
    # Store only small, non-sensitive metadata for owner diagnostics.
    command=interaction.command
    name=getattr(command,"qualified_name","unknown")
    actual=getattr(error,"original",error)
    bot.recent_command_errors.append((interaction.guild_id,int(time.time()),name,type(actual).__name__))
    if isinstance(error,discord.app_commands.CheckFailure):
        message="You do not have permission to use this command."
    elif isinstance(error,discord.app_commands.CommandOnCooldown):
        message=f"Command on cooldown. Try again in {error.retry_after:.0f} seconds."
    else:
        message="Rockstar encountered a command error. Please try again."
        logging.getLogger(__name__).error("Application command %s failed: %s",name,type(actual).__name__,
                                           exc_info=(type(actual),actual,actual.__traceback__))
    try:
        if interaction.response.is_done():
            await interaction.followup.send(message,ephemeral=True)
        else:
            await interaction.response.send_message(message,ephemeral=True)
    except discord.HTTPException:
        logging.getLogger(__name__).warning("Unable to send command error response")


@bot.event
async def on_ready():

    print("--------------------------------")
    print(f"⭐ Rockstar online as {bot.user}")
    print("--------------------------------")


if __name__=="__main__":
    bot.run(TOKEN)
