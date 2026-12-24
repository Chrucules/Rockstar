import asyncio
import discord
from discord.ext import commands

from utils.embeds import create_embed


def safe_afk_text(text):
    return discord.utils.escape_markdown(discord.utils.escape_mentions(text))


class Utility(commands.Cog):

    def __init__(self, bot):
        self.bot = bot
        self.afk_members = {}
        self.afk_locks = [asyncio.Lock() for _ in range(64)]

    async def cog_load(self):
        self.afk_pool = self.bot.get_cog("Economy").db.pool
        async with self.afk_pool.acquire() as conn:
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS rockstar_afk (
                    guild_id BIGINT NOT NULL,
                    user_id BIGINT NOT NULL,
                    reason TEXT NOT NULL,
                    original_nick TEXT,
                    afk_nick TEXT,
                    PRIMARY KEY (guild_id, user_id)
                )
            """)
            rows = await conn.fetch("SELECT * FROM rockstar_afk")
        self.afk_members = {
            (row["guild_id"], row["user_id"]): (
                row["reason"], row["original_nick"], row["afk_nick"]
            ) for row in rows
        }

    def afk_lock(self, key):
        return self.afk_locks[hash(key) % len(self.afk_locks)]

    @discord.app_commands.command(
        name="afk", description="Set your AFK status and reason"
    )
    @discord.app_commands.guild_only()
    @discord.app_commands.describe(reason="What are you doing while away?")
    async def afk(
        self, interaction: discord.Interaction,
        reason: discord.app_commands.Range[str, 1, 200]
    ):
        reason = reason.strip()
        if not reason:
            await interaction.response.send_message(
                "Please enter an AFK reason.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        member = interaction.user
        key = (interaction.guild_id, member.id)
        async with self.afk_lock(key):
            previous = self.afk_members.get(key)
            if previous is not None:
                original, target = previous[1:]
                if target is not None and member.nick not in (original, target):
                    original, target = member.nick, None
            else:
                original, target = member.nick, None
            if target is None:
                original = member.nick
                name = member.display_name
                if not name.startswith("[afk] "):
                    target = "[afk] " + name[:26]
            await self.afk_pool.execute("""
                INSERT INTO rockstar_afk (guild_id,user_id,reason,original_nick,afk_nick)
                VALUES ($1,$2,$3,$4,$5)
                ON CONFLICT (guild_id,user_id) DO UPDATE
                SET reason=EXCLUDED.reason, original_nick=EXCLUDED.original_nick,
                    afk_nick=EXCLUDED.afk_nick
            """, *key, reason, original, target)
            self.afk_members[key] = (reason, original, target)
            warning = ""
            if target is not None and member.nick != target:
                try:
                    await member.edit(nick=target, reason="Rockstar AFK")
                except discord.HTTPException:
                    warning = ("\nYour AFK status is active, but I couldn't change "
                               "your nickname. Check my Manage Nicknames permission "
                               "and role hierarchy.")
        await interaction.followup.send(
            embed=create_embed("AFK", f"You are now AFK doing **{safe_afk_text(reason)}**.{warning}"),
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )

    async def clear_afk(self, member):
        key = (member.guild.id, member.id)
        async with self.afk_lock(key):
            entry = self.afk_members.get(key)
            if entry is None:
                return None
            _, original, target = entry
            warning = ""
            if target is not None:
                try:
                    # Check the live nickname so a moderator's later edit is preserved.
                    current = await member.guild.fetch_member(member.id)
                    if current.nick == target:
                        await current.edit(nick=original, reason="Rockstar AFK ended")
                except discord.HTTPException:
                    warning = "\nI couldn't verify or restore your nickname; you may need to remove the AFK tag manually."
            await self.afk_pool.execute(
                "DELETE FROM rockstar_afk WHERE guild_id=$1 AND user_id=$2", *key
            )
            self.afk_members.pop(key, None)
            return warning

    @commands.Cog.listener()
    async def on_message(self, message):
        if message.guild is None or message.author.bot or message.webhook_id is not None:
            return
        guild_id = message.guild.id
        if (guild_id, message.author.id) in self.afk_members:
            warning = await self.clear_afk(message.author)
            if warning is not None:
                try:
                    # Mentions in embeds don't notify; send a real, scoped content ping.
                    await message.channel.send(
                        f"{message.author.mention} is no longer AFK.{warning}",
                        allowed_mentions=discord.AllowedMentions(
                            everyone=False, roles=False, users=[message.author], replied_user=False
                        )
                    )
                except discord.HTTPException:
                    pass
        lines = []
        seen = {message.author.id}
        for member in message.mentions:
            if member.id in seen:
                continue
            seen.add(member.id)
            entry = self.afk_members.get((guild_id, member.id))
            if entry is not None:
                lines.append(f"<@{member.id}> is AFK doing **{safe_afk_text(entry[0])}**.")
        # Group notices without exceeding Discord's embed description limit.
        batches = []
        current = ""
        for line in lines:
            if current and len(current) + len(line) + 1 > 3500:
                batches.append(current)
                current = ""
            current += ("\n" if current else "") + line
        if current:
            batches.append(current)
        for body in batches:
            try:
                await message.channel.send(
                    embed=create_embed("AFK", body),
                    allowed_mentions=discord.AllowedMentions.none()
                )
            except discord.HTTPException:
                break

    @commands.Cog.listener()
    async def on_member_remove(self, member):
        key = (member.guild.id, member.id)
        if key not in self.afk_members:
            return
        async with self.afk_lock(key):
            await self.afk_pool.execute(
                "DELETE FROM rockstar_afk WHERE guild_id=$1 AND user_id=$2", *key
            )
            self.afk_members.pop(key, None)



    @discord.app_commands.command(
        name="ping",
        description="Check Rockstar latency"
    )
    async def ping(self, interaction: discord.Interaction):

        latency = round(self.bot.latency * 1000)

        embed = create_embed(
            "Ping",
            f"🏓 Pong!\nLatency: `{latency}ms`"
        )

        await interaction.response.send_message(
            embed=embed
        )


    @discord.app_commands.command(
        name="avatar",
        description="View a user's avatar"
    )
    async def avatar(
        self,
        interaction: discord.Interaction,
        user: discord.User = None
    ):

        user = user or interaction.user

        embed = create_embed(
            "Avatar",
            f"User: {user.mention}\nID: `{user.id}`"
        )

        embed.set_image(
            url=user.display_avatar.url
        )

        await interaction.response.send_message(
            embed=embed
        )


    @discord.app_commands.command(
        name="userinfo",
        description="View user information"
    )
    async def userinfo(
        self,
        interaction: discord.Interaction,
        user: discord.Member = None
    ):

        user = user or interaction.user

        embed = create_embed(
            "User Information",
            (
                f"👤 User: {user.mention}\n"
                f"🆔 ID: `{user.id}`\n"
                f"📅 Created: <t:{int(user.created_at.timestamp())}:F>\n" +
                (f"📥 Joined: <t:{int(user.joined_at.timestamp())}:F>" if getattr(user, "joined_at", None) else "📥 Joined: Unknown")
            )
        )

        embed.set_thumbnail(
            url=user.display_avatar.url
        )

        await interaction.response.send_message(
            embed=embed
        )


    @discord.app_commands.command(
        name="id",
        description="Get your Discord ID"
    )
    async def get_id(
        self,
        interaction: discord.Interaction
    ):

        embed = create_embed(
            "Discord ID",
            f"Your ID is:\n`{interaction.user.id}`"
        )

        await interaction.response.send_message(
            embed=embed
        )


    @discord.app_commands.command(
        name="banner",
        description="View a user's banner"
    )
    async def banner(
        self,
        interaction: discord.Interaction,
        user: discord.User = None
    ):

        user = user or interaction.user

        fetched = await self.bot.fetch_user(user.id)

        if fetched.banner:

            embed = create_embed(
                "Banner",
                f"User: {user.mention}"
            )

            embed.set_image(
                url=fetched.banner.url
            )

        else:

            embed = create_embed(
                "Banner",
                "This user does not have a banner."
            )

        await interaction.response.send_message(
            embed=embed
        )


async def setup(bot):
    await bot.add_cog(
        Utility(bot)
    )