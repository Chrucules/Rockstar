import discord

from config import (
    BOT_NAME,
    EMBED_COLOR,
    FOOTER_TEXT,
    DEFAULT_GIF
)


def create_embed(
    title,
    description,
    color=EMBED_COLOR,
    gif=None
):

    embed = discord.Embed(
        title=f"{BOT_NAME} | {title}",
        description=description,
        color=color
    )

    embed.set_footer(
        text=FOOTER_TEXT
    )

    embed.timestamp = discord.utils.utcnow()

    if gif:
        embed.set_image(url=gif)

    elif DEFAULT_GIF:
        embed.set_image(url=DEFAULT_GIF)

    return embed


def success(message):
    return create_embed(
        "Success",
        f"✅ {message}",
        color=0x00FF00
    )


def error(message):
    return create_embed(
        "Error",
        f"❌ {message}",
        color=0xFF0000
    )


def info(message):
    return create_embed(
        "Information",
        f"ℹ️ {message}"
    )


def branded_embed(*args, section, **kwargs):
    """Consistent gold branding for feature-specific embeds."""
    kwargs.pop("colour", None)
    kwargs["color"] = EMBED_COLOR
    embed = discord.Embed(*args, **kwargs)
    embed.set_footer(text=f"⭐ Rockstar {section}\\n{FOOTER_TEXT}".replace("\\n", "\n"))
    return embed


def section_helpers(section):
    def create(title, description, color=EMBED_COLOR, gif=None):
        embed = create_embed(title, description, color=EMBED_COLOR, gif=gif)
        embed.set_footer(text=f"⭐ Rockstar {section}\n{FOOTER_TEXT}")
        return embed
    def ok(message):
        return create("Success", f"✅ {message}")
    def fail(message):
        return create("Error", f"❌ {message}")
    def information(message):
        return create("Information", f"ℹ️ {message}")
    return create, ok, fail, information


def duel_error_message(exc):
    """Public multiplayer failures must not expose another player's account controls."""
    message = str(exc)
    if (message.startswith(("Insufficient funds for ", "Daily casino wager limit reached for "))
            or message in ("Outgoing economy transactions are frozen for this account.",
                           "Your casino self-exclusion is active.")):
        return "Both players must have enough available credits and be eligible to wager. No wager was placed."
    return message
