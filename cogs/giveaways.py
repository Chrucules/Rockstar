"""Simple public Discord giveaways with persistent buttons and scheduled draws."""
import asyncio
import logging
import discord
from discord import app_commands
from discord.ext import commands, tasks
import config
from utils.embeds import branded_embed
from utils.giveaways import GiveawayError, GiveawayStore, duration_seconds, message_id

log=logging.getLogger(__name__)
NO_MENTIONS=discord.AllowedMentions.none()

def giveaway_embed(row):
    status=row["status"]
    embed=branded_embed(section="Giveaways",title="🎉 "+row["prize"])
    embed.add_field(name="Hosted by",value=f"<@{row['host_id']}>",inline=True)
    embed.add_field(name="Entries",value=str(row["entries"]),inline=True)
    embed.add_field(name="Winners",value=str(row["winner_count"]),inline=True)
    if status=="active":
        embed.description="Press **Enter** to join this free giveaway!"
        embed.add_field(name="Ends",value=f"<t:{int(row['ends_at'].timestamp())}:R>",inline=False)
    elif status=="canceled":
        embed.description="**Giveaway canceled.**"
    else:
        winners=", ".join(f"<@{uid}>" for uid in row["winners"])
        embed.description="**Giveaway ended.**" if row["draw_number"]==1 else "**Giveaway rerolled.**"
        embed.add_field(name="Selected winners",value=winners or "No entries — no winners.",inline=False)
    embed.add_field(name="Giveaway ID",value=str(row["message_id"]),inline=False)
    return embed

class GiveawayView(discord.ui.View):
    def __init__(self,cog):
        super().__init__(timeout=None)
        self.cog=cog

    @discord.ui.button(label="Enter",emoji="🎉",style=discord.ButtonStyle.success,custom_id="rockstar:giveaway:enter:v1")
    async def enter(self,interaction:discord.Interaction,button:discord.ui.Button):
        await self.cog.entry(interaction,True)

    @discord.ui.button(label="Leave",style=discord.ButtonStyle.danger,custom_id="rockstar:giveaway:leave:v1")
    async def leave(self,interaction:discord.Interaction,button:discord.ui.Button):
        await self.cog.entry(interaction,False)

    async def on_error(self,interaction,error,item):
        log.error("Giveaway component failed",exc_info=(type(error),error,error.__traceback__))
        try:
            if interaction.response.is_done():
                await interaction.followup.send("Unable to complete the giveaway action. Try again.",ephemeral=True)
            else:
                await interaction.response.send_message("Unable to complete the giveaway action. Try again.",ephemeral=True)
        except discord.HTTPException:
            pass

class Giveaways(commands.Cog):
    giveaway=app_commands.Group(name="giveaway",description="Manage free giveaways",guild_only=True,
                                default_permissions=discord.Permissions(manage_messages=True))

    def __init__(self,bot):
        self.bot=bot
        self.store=None
        self.view=None
        self.delivery_lock=asyncio.Lock()

    async def cog_load(self):
        self.store=GiveawayStore(self.bot.get_cog("Economy").db.pool)
        await self.store.initialize()
        # A global persistent view routes existing messages after any restart.
        self.view=GiveawayView(self)
        self.bot.add_view(self.view)
        self.process.start()

    async def cog_unload(self):
        self.process.cancel()
        if self.view is not None:
            self.view.stop()

    async def entry(self,i,join):
        if i.guild_id is None or i.message is None or i.user.bot:
            await i.response.send_message("Only server members can enter giveaways.",ephemeral=True)
            return
        if not config.BOT_ENABLED and i.user.id!=config.OWNER_ID:
            await i.response.send_message("⭐ Rockstar is currently disabled.",ephemeral=True)
            return
        await i.response.defer(ephemeral=True,thinking=True)
        try:
            result=await self.store.entry(i.message.id,i.guild_id,i.channel_id,i.user.id,join)
        except GiveawayError as exc:
            await i.followup.send(str(exc),ephemeral=True)
            return
        await i.followup.send(result,ephemeral=True)
        await self.deliver(i.message.id)

    async def deliver(self,mid):
        # One publisher per process; revisions prevent a stale count being
        # marked clean if another entry arrives during a Discord request.
        async with self.delivery_lock:
            # Guard against overlapping Railway containers as well as local
            # concurrent callbacks. DB mutations use separate connections.
            async with self.store.pool.acquire() as lock_conn,lock_conn.transaction():
                if not await lock_conn.fetchval("SELECT pg_try_advisory_xact_lock($1::bigint)",mid):
                    return
                await self._deliver_locked(mid)

    async def _deliver_locked(self,mid):
        row=await self.store.snapshot(mid)
        if row is None:
            return
        if row["synced_revision"]>=row["revision"] and row["announced_draw"]>=row["draw_number"]:
            return
        try:
            channel=self.bot.get_channel(row["channel_id"]) or await self.bot.fetch_channel(row["channel_id"])
        except discord.NotFound:
            # Deleted channels cannot receive further updates.
            await self.store.mark_synced(mid,row["revision"])
            await self.store.mark_announced(mid,row["draw_number"])
            return
        except discord.HTTPException:
            log.warning("Giveaway channel unavailable: %s",mid)
            return
        if row["synced_revision"]<row["revision"]:
            try:
                msg=channel.get_partial_message(mid)
                await msg.edit(embed=giveaway_embed(row),
                    view=GiveawayView(self) if row["status"]=="active" else None,
                    allowed_mentions=NO_MENTIONS)
            except discord.NotFound:
                # The original message was deleted. Final announcements can
                # still be posted to the surviving channel.
                pass
            except discord.HTTPException:
                log.warning("Giveaway message update failed: %s",mid)
                return
            await self.store.mark_synced(mid,row["revision"])
        if row["announced_draw"]<row["draw_number"]:
            if row["winners"]:
                mentions=" ".join(f"<@{uid}>" for uid in row["winners"])
                link=f"https://discord.com/channels/{row['guild_id']}/{row['channel_id']}/{mid}"
                try:
                    await channel.send(f"🎉 Congratulations {mentions}! You won the giveaway! {link}",
                        nonce=f"{mid}:{row['draw_number']}",
                        allowed_mentions=discord.AllowedMentions(users=True,roles=False,everyone=False,replied_user=False))
                except discord.HTTPException:
                    log.warning("Giveaway winner announcement failed: %s",mid)
                    return
            await self.store.mark_announced(mid,row["draw_number"])

    @tasks.loop(seconds=10)
    async def process(self):
        try:
            for row in await self.store.due():
                await self.store.finish(row["message_id"],row["guild_id"],"expire")
            for row in await self.store.dirty():
                await self.deliver(row["message_id"])
        except Exception:
            log.exception("Giveaway background processing failed")

    @process.before_loop
    async def before_process(self):
        await self.bot.wait_until_ready()

    @giveaway.command(name="start",description="Start a free giveaway in this channel")
    @app_commands.checks.has_permissions(manage_messages=True)
    @app_commands.describe(prize="Prize name",duration="For example 30m, 2h, 1d, or 1w",winners="Number of winners (1–20)")
    async def start(self,i:discord.Interaction,prize:app_commands.Range[str,1,150],duration:str,
                    winners:app_commands.Range[int,1,20]=1):
        await i.response.defer(ephemeral=True,thinking=True)
        try:
            seconds=duration_seconds(duration)
            prize=prize.strip()
            if not prize:
                raise GiveawayError("Enter a prize name.")
        except GiveawayError as exc:
            await i.followup.send(str(exc),ephemeral=True)
            return
        # Publish without buttons until the durable row exists.
        try:
            msg=await i.channel.send(embed=branded_embed(section="Giveaways",title="🎉 "+prize,
                description="Setting up giveaway…"),allowed_mentions=NO_MENTIONS)
        except discord.HTTPException:
            await i.followup.send("I couldn't post here. Check my Send Messages and Embed Links permissions.",ephemeral=True)
            return
        try:
            await self.store.create(msg.id,i.guild_id,i.channel_id,i.user.id,prize,winners,seconds)
        except Exception:
            try:
                await msg.delete()
            except discord.HTTPException:
                pass
            raise
        await i.followup.send(f"Giveaway created! {msg.jump_url}\nGiveaway ID: `{msg.id}`",ephemeral=True)
        await self.deliver(msg.id)

    async def manage(self,i,giveaway_id,operation):
        await i.response.defer(ephemeral=True,thinking=True)
        try:
            mid=message_id(giveaway_id)
            await self.store.finish(mid,i.guild_id,operation)
        except GiveawayError as exc:
            await i.followup.send(str(exc),ephemeral=True)
            return
        await i.followup.send({"end":"Giveaway ended.","cancel":"Giveaway canceled.","reroll":"New winners selected."}[operation],ephemeral=True)
        await self.deliver(mid)

    @giveaway.command(name="end",description="End a giveaway early and randomly choose winners")
    @app_commands.checks.has_permissions(manage_messages=True)
    async def end(self,i:discord.Interaction,giveaway_id:str):
        await self.manage(i,giveaway_id,"end")

    @giveaway.command(name="cancel",description="Cancel a giveaway without selecting winners")
    @app_commands.checks.has_permissions(manage_messages=True)
    async def cancel(self,i:discord.Interaction,giveaway_id:str):
        await self.manage(i,giveaway_id,"cancel")

    @giveaway.command(name="reroll",description="Select new winners from previously unselected entrants")
    @app_commands.checks.has_permissions(manage_messages=True)
    async def reroll(self,i:discord.Interaction,giveaway_id:str):
        await self.manage(i,giveaway_id,"reroll")

async def setup(bot):
    await bot.add_cog(Giveaways(bot))
