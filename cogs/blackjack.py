import secrets
import json
import discord
from utils.embeds import branded_embed
from discord import app_commands
from discord.ext import commands, tasks
import logging
from utils.database import EconomyError

def score(cards):
    total=sum(min(c,10) if c!=1 else 11 for c in cards)
    aces=cards.count(1)
    while total>21 and aces:
        total-=10
        aces-=1
    return total

def card_labels(cards):
    """Display standard card ranks. Do not invent suits for the rank-only deck."""
    ranks = {1: "A", 11: "J", 12: "Q", 13: "K"}
    return " · ".join(ranks.get(card, str(card)) for card in cards)


def hand_display(player, dealer, *, reveal=False):
    """Always show the player's numeric score; never expose a hidden dealer card."""
    dealer_cards = card_labels(dealer) if reveal else card_labels(dealer[:1]) + " · ?"
    dealer_score = score(dealer if reveal else dealer[:1])
    dealer_label = "Dealer total" if reveal else "Dealer visible total"
    return (f"**Your cards:** {card_labels(player)}\n"
            f"**Your total: {score(player)}**\n\n"
            f"**Dealer cards:** {dealer_cards}\n"
            f"**{dealer_label}: {dealer_score}**")


def deck():
    cards=list(range(1,14))*4
    secrets.SystemRandom().shuffle(cards)
    return cards

def settle_return(player,dealer,cards,wager):
    """Return stake-inclusive winnings, with natural blackjack priority."""
    natural=len(player)==2 and score(player)==21
    dealer_natural=len(dealer)==2 and score(dealer)==21
    if not natural and not dealer_natural and score(player)<=21:
        while score(dealer)<17:
            dealer.append(cards.pop())
    ps,ds=score(player),score(dealer)
    if ps>21 or (dealer_natural and not natural):
        return 0
    if natural and not dealer_natural:
        return wager*5//2
    if ds>21 or ps>ds:
        return wager*2
    return wager if ps==ds else 0

class Controls(discord.ui.View):
    def __init__(self,cog,game,owner,revision):
        super().__init__(timeout=180)
        self.cog=cog
        self.game=game
        self.owner=owner
        self.revision=revision
        for action in ("hit","stand"):
            button=discord.ui.Button(label=action.title(),style=discord.ButtonStyle.primary if action=="hit" else discord.ButtonStyle.secondary,custom_id=f"rc:bj:{game}:{revision}:{action}")
            async def callback(i,action=action):
                await self.cog.play(i,action,expected=self.game,revision=self.revision,source=self)
            button.callback=callback
            self.add_item(button)

    async def interaction_check(self,i):
        if i.user.id!=self.owner:
            await i.response.send_message("This is not your game.",ephemeral=True)
            return False
        return True

class Blackjack(commands.Cog):
    def __init__(self,bot):
        self.bot=bot

    async def schema(self,c):
        await c.execute("SELECT pg_advisory_xact_lock(748291038)")
        await c.execute("""CREATE TABLE IF NOT EXISTS rc_blackjack (
            guild_id BIGINT NOT NULL,user_id BIGINT NOT NULL,game_id TEXT NOT NULL,
            wager BIGINT NOT NULL,state TEXT NOT NULL,PRIMARY KEY(guild_id,user_id))""")
        await c.execute("ALTER TABLE rc_blackjack ADD COLUMN IF NOT EXISTS expires TIMESTAMPTZ NOT NULL DEFAULT now()+interval '3 minutes'")

    async def cog_load(self):
        self.expire_games.start()

    async def cog_unload(self):
        self.expire_games.cancel()

    @tasks.loop(seconds=15)
    async def expire_games(self):
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            return
        db=economy.db
        try:
            async with db.pool.acquire() as c,c.transaction():
                await self.schema(c)
                rows=await c.fetch("SELECT * FROM rc_blackjack WHERE expires<=now() ORDER BY guild_id,user_id LIMIT 50 FOR UPDATE")
                for row in rows:
                    state=json.loads(row["state"])
                    p,d,cards=state["player"],state["dealer"],state["deck"]
                    wager=row["wager"]
                    payout=settle_return(p,d,cards,wager)
                    await db.payout(c,row["guild_id"],row["user_id"],row["game_id"]+":result","blackjack:result",payout)
                    await c.execute("DELETE FROM rc_blackjack WHERE guild_id=$1 AND user_id=$2",row["guild_id"],row["user_id"])
        except Exception:
            logging.getLogger(__name__).exception("Blackjack expiration failed")

    @expire_games.before_loop
    async def before_expire(self):
        await self.bot.wait_until_ready()

    async def play(self,i,action,wager=0,expected=None,revision=None,source=None):
        await i.response.defer(ephemeral=False,thinking=source is None)
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None or i.guild_id is None:
            await i.followup.send("Economy unavailable.",ephemeral=source is not None,allowed_mentions=discord.AllowedMentions.none())
            return
        db=economy.db
        active=False
        try:
            async with db.pool.acquire() as c,c.transaction():
                await self.schema(c)
                g,u=i.guild_id,i.user.id
                await db.account(c,g,u)
                row=await c.fetchrow("SELECT *,expires<=clock_timestamp() AS expired FROM rc_blackjack WHERE guild_id=$1 AND user_id=$2 FOR UPDATE",g,u)
                if row is None:
                    if action!="start" or not wager:
                        raise EconomyError("No active blackjack game. Start a new one with /blackjack.")
                    cards=deck()
                    state={"player":[cards.pop(),cards.pop()],"dealer":[cards.pop(),cards.pop()],"deck":cards}
                    game=str(i.id)
                    await db.stake(c,g,u,game+":stake","blackjack:stake",wager)
                else:
                    state=json.loads(row["state"])
                    game,wager=row["game_id"],row["wager"]
                    if expected is not None and (expected!=game or revision!=state.get("revision",0)):
                        raise EconomyError("These controls are outdated. Resume with /blackjack.")
                p,d,cards=state["player"],state["dealer"],state["deck"]
                natural=len(p)==2 and score(p)==21
                dealer_natural=len(d)==2 and score(d)==21
                expired=bool(row and row["expired"])
                if action=="hit" and row is not None and not expired and not natural and not dealer_natural:
                    p.append(cards.pop())
                    state["revision"]=state.get("revision",0)+1
                finished=expired or natural or dealer_natural or score(p)>=21 or action=="stand"
                if finished:
                    payout=settle_return(p,d,cards,wager)
                    ps=score(p)
                    await db.payout(c,g,u,game+":result","blackjack:result",payout)
                    await c.execute("DELETE FROM rc_blackjack WHERE guild_id=$1 AND user_id=$2",g,u)
                    outcome="Push — stake returned." if payout==wager else "You win!" if payout>wager else "Bust!" if ps>21 else "Dealer wins."
                    body=(("Time expired — automatically stood.\n" if expired else "")
                          + f"**{outcome}**\n\n" + hand_display(p,d,reveal=True)
                          + f"\n\n**Wager:** {wager:,} RC\n**Return:** {payout:,} RC\n**Net:** {payout-wager:+,} RC")
                else:
                    await c.execute("""INSERT INTO rc_blackjack(guild_id,user_id,game_id,wager,state) VALUES($1,$2,$3,$4,$5)
                        ON CONFLICT(guild_id,user_id) DO UPDATE SET state=EXCLUDED.state,expires=now()+interval '3 minutes'""",g,u,game,wager,json.dumps(state))
                    active=True
                    body=hand_display(p,d)+f"\n\n**Wager:** {wager:,} RC"
        except EconomyError as exc:
            await i.followup.send(embed=branded_embed(section="Casino",title="⭐ Blackjack",description=str(exc)),ephemeral=source is not None,allowed_mentions=discord.AllowedMentions.none())
            return
        embed=branded_embed(section="Casino",title="⭐ Blackjack",description=body,color=0xFFD700)
        view=Controls(self,game,i.user.id,state.get("revision",0)) if active else None
        if source is not None:
            # A deferred component update edits the clicked message. None is
            # valid for EDIT (removes controls), not for a webhook SEND.
            await i.edit_original_response(embed=embed,view=view,allowed_mentions=discord.AllowedMentions.none())
            source.stop()
        else:
            await i.followup.send(embed=embed,ephemeral=False,allowed_mentions=discord.AllowedMentions.none(),**({"view":view} if view is not None else {}))

    @app_commands.command(description="Start or resume blackjack with Hit and Stand")
    @app_commands.guild_only()
    async def blackjack(self,interaction:discord.Interaction,wager:app_commands.Range[int,1,1000000]):
        await self.play(interaction,"start",wager)

async def setup(bot):
    await bot.add_cog(Blackjack(bot))


