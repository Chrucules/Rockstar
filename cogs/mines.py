import math
import secrets
import discord
from utils.embeds import branded_embed
from discord import app_commands
from discord.ext import commands
from utils.database import EconomyError

class MineBoard(discord.ui.View):
    def __init__(self,cog,owner,game,revealed):
        super().__init__(timeout=180)
        self.partner=None
        self.message=None
        for tile in range(1,26):
            button=discord.ui.Button(label=str(tile) if tile not in revealed else "💎",style=discord.ButtonStyle.secondary if tile not in revealed else discord.ButtonStyle.success,disabled=tile in revealed,row=(tile-1)//5,custom_id=f"rc:mines:{game}:{len(revealed)}:{tile}")
            async def callback(i,tile=tile):
                if i.user.id!=owner:
                    await i.response.send_message("Not your game.",ephemeral=True)
                    return
                await cog.reveal_tile(i,tile,game,len(revealed),source=self)
            button.callback=callback
            self.add_item(button)

class CashoutView(discord.ui.View):
    def __init__(self,cog,owner,game,revision):
        super().__init__(timeout=180)
        self.partner=None
        self.message=None
        button=discord.ui.Button(label="Cash Out",style=discord.ButtonStyle.success,custom_id=f"rc:mines:cash:{game}:{revision}")
        async def callback(i):
            if i.user.id!=owner:
                await i.response.send_message("Not your game.",ephemeral=True)
                return
            await cog.cashout_game(i,game,revision,source=self)
        button.callback=callback
        self.add_item(button)

class Mines(commands.Cog):
    mines=app_commands.Group(name="mines",description="Play fictional credit mines",guild_only=True)
    def __init__(self,bot):
        self.bot=bot

    async def run(self,i,action,expected=None,revision=None,source=None):
        await i.response.defer(ephemeral=False,thinking=source is None)
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await i.followup.send("Economy unavailable.",ephemeral=source is not None,allowed_mentions=discord.AllowedMentions.none())
            return
        db=economy.db
        view=None
        cash_view=None
        try:
            async with db.pool.acquire() as c,c.transaction():
                await c.execute("SELECT pg_advisory_xact_lock(748291035)")
                await c.execute("""CREATE TABLE IF NOT EXISTS rc_mines (
                    guild_id BIGINT NOT NULL,user_id BIGINT NOT NULL,game_id TEXT NOT NULL,
                    wager BIGINT NOT NULL,bombs INTEGER[] NOT NULL,revealed INTEGER[] NOT NULL,
                    PRIMARY KEY(guild_id,user_id))""")
                g,u=i.guild_id,i.user.id
                await db.account(c,g,u)
                row=await c.fetchrow("SELECT * FROM rc_mines WHERE guild_id=$1 AND user_id=$2 FOR UPDATE",g,u)
                if expected is not None and (not row or row["game_id"]!=expected or len(row["revealed"])!=revision):
                    raise EconomyError("Outdated board. Use /mines board.")
                body=await action(db,c,g,u,row)
                current=await c.fetchrow("SELECT game_id,revealed FROM rc_mines WHERE guild_id=$1 AND user_id=$2",g,u)
                if current:
                    view=MineBoard(self,u,current["game_id"],current["revealed"])
                    cash_view=CashoutView(self,u,current["game_id"],len(current["revealed"]))
        except EconomyError as exc:
            await i.followup.send(embed=branded_embed(section="Casino",title="⭐ Mines",description=str(exc)),ephemeral=source is not None,allowed_mentions=discord.AllowedMentions.none())
            return
        embed=branded_embed(section="Casino",title="⭐ Mines",description=body,color=0xFFD700)
        if source is None:
            message=await i.followup.send(embed=embed,ephemeral=False,wait=True,allowed_mentions=discord.AllowedMentions.none(),**({"view":view} if view is not None else {}))
            if view is not None:
                view.message=message
                cash_view.message=await i.followup.send("Collect your current return:",view=cash_view,ephemeral=False,wait=True,allowed_mentions=discord.AllowedMentions.none())
                view.partner=cash_view
                cash_view.partner=view
            return
        partner=source.partner
        # Keep the 25-tile grid and separate cashout button in sync. Edit
        # the clicked message via its new interaction token.
        message=await i.edit_original_response(embed=embed,content=None,view=view,allowed_mentions=discord.AllowedMentions.none())
        source.stop()
        if view is None:
            # Terminal result, including mine hit or cashout.
            if partner is not None:
                partner.stop()
                if partner.message is not None:
                    try:
                        await partner.message.edit(content="Game ended.",embed=None,view=None)
                    except discord.HTTPException:
                        pass
            return
        view.message=message
        # Revealing a safe tile advances the revision of both controls.
        # Refresh the companion button, or send a new one if its token expired.
        if partner is not None:
            partner.stop()
            if partner.message is not None:
                try:
                    cash_view.message=await partner.message.edit(content="Collect your current return:",view=cash_view)
                except discord.HTTPException:
                    pass
        if cash_view.message is None:
            cash_view.message=await i.followup.send("Collect your current return:",view=cash_view,ephemeral=False,wait=True,allowed_mentions=discord.AllowedMentions.none())
        view.partner=cash_view
        cash_view.partner=view

    def payout(self,row,revealed):
        n=len(revealed)
        return min(100000000,row["wager"]*97*math.comb(25,n)//(100*math.comb(25-len(row["bombs"]),n))) if n else row["wager"]

    def board(self,revealed):
        return "\n".join(" ".join("💎" if x in revealed else f"`{x:02}`" for x in range(y,y+5)) for y in range(1,26,5))

    @mines.command(name="start",description="Start a persistent 25-tile mines game")
    async def start(self,interaction:discord.Interaction,wager:app_commands.Range[int,1,1000000],mines:app_commands.Range[int,1,24]):
        async def action(db,c,g,u,row):
            if row:
                raise EconomyError("Finish your existing game first.")
            game=str(interaction.id)
            bombs=secrets.SystemRandom().sample(range(1,26),mines)
            await db.stake(c,g,u,game+":stake","mines:stake",wager)
            await c.execute("INSERT INTO rc_mines VALUES($1,$2,$3,$4,$5,$6)",g,u,game,wager,bombs,[])
            return self.board([])+f"\n{mines} mines. Use /mines reveal or /mines cashout."
        await self.run(interaction,action)

    @mines.command(name="reveal",description="Reveal one numbered tile")
    async def reveal(self,interaction:discord.Interaction,tile:app_commands.Range[int,1,25]):
        await self.reveal_tile(interaction,tile)

    async def reveal_tile(self,interaction,tile,expected=None,revision=None,source=None):
        async def action(db,c,g,u,row):
            if not row:
                raise EconomyError("No active game.")
            if tile in row["revealed"]:
                raise EconomyError("Already revealed.")
            if tile in row["bombs"]:
                await db.payout(c,g,u,row["game_id"]+":result","mines:result",0)
                await c.execute("DELETE FROM rc_mines WHERE guild_id=$1 AND user_id=$2",g,u)
                return "💥 Mine hit. Wager lost."
            revealed=row["revealed"]+[tile]
            payout=self.payout(row,revealed)
            if len(revealed)==25-len(row["bombs"]):
                await db.payout(c,g,u,row["game_id"]+":result","mines:result",payout)
                await c.execute("DELETE FROM rc_mines WHERE guild_id=$1 AND user_id=$2",g,u)
                return f"All safe tiles found! Return: {payout:,} RC."
            await c.execute("UPDATE rc_mines SET revealed=$3 WHERE guild_id=$1 AND user_id=$2",g,u,revealed)
            return self.board(revealed)+f"\nCashout: {payout:,} RC."
        await self.run(interaction,action,expected,revision,source)

    @mines.command(name="cashout",description="Collect the current mines return")
    async def cashout(self,interaction:discord.Interaction):
        await self.cashout_game(interaction)

    async def cashout_game(self,interaction,expected=None,revision=None,source=None):
        async def action(db,c,g,u,row):
            if not row:
                raise EconomyError("No active game.")
            payout=self.payout(row,row["revealed"])
            await db.payout(c,g,u,row["game_id"]+":result","mines:result",payout)
            await c.execute("DELETE FROM rc_mines WHERE guild_id=$1 AND user_id=$2",g,u)
            return f"Cashed out {payout:,} RC."
        await self.run(interaction,action,expected,revision,source)

    @mines.command(name="board",description="Resume viewing your active board")
    async def status(self,interaction:discord.Interaction):
        async def action(db,c,g,u,row):
            if not row:
                raise EconomyError("No active game.")
            return self.board(row["revealed"])+f"\nCashout: {self.payout(row,row['revealed']):,} RC."
        await self.run(interaction,action)

async def setup(bot):
    await bot.add_cog(Mines(bot))

