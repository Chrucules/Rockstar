import discord
from utils.embeds import branded_embed
import json
from utils.poker import shuffled_deck, best_hand, distribute_pots, validate_chips
from discord import app_commands
from discord.ext import commands, tasks
import logging
from utils.database import EconomyError

class Poker(commands.Cog):
    poker=app_commands.Group(name="poker",description="Texas Hold'em tables",guild_only=True)
    def __init__(self,bot):
        self.bot=bot

    async def schema(self,c):
        await c.execute("SELECT pg_advisory_xact_lock(748291039)")
        await c.execute("""CREATE TABLE IF NOT EXISTS rc_poker_tables (
            id BIGINT PRIMARY KEY,guild_id BIGINT NOT NULL,host BIGINT NOT NULL,
            buyin BIGINT NOT NULL CHECK(buyin>0),status TEXT NOT NULL DEFAULT 'waiting');
            CREATE TABLE IF NOT EXISTS rc_poker_seats (
            table_id BIGINT REFERENCES rc_poker_tables(id) ON DELETE CASCADE,
            guild_id BIGINT NOT NULL,user_id BIGINT NOT NULL,
            stack BIGINT NOT NULL CHECK(stack>=0),PRIMARY KEY(table_id,user_id),
            UNIQUE(guild_id,user_id))""")
        await c.execute("ALTER TABLE rc_poker_tables ADD COLUMN IF NOT EXISTS hand TEXT")
        await c.execute("""CREATE TABLE IF NOT EXISTS rc_poker_results (table_id BIGINT NOT NULL,guild_id BIGINT NOT NULL,user_id BIGINT NOT NULL,buyin BIGINT NOT NULL,returned BIGINT NOT NULL,PRIMARY KEY(table_id,user_id))""")

        await c.execute("ALTER TABLE rc_poker_tables ADD COLUMN IF NOT EXISTS expires TIMESTAMPTZ NOT NULL DEFAULT now()+interval '15 minutes'")
        await c.execute("""CREATE TABLE IF NOT EXISTS rc_poker_actions (
            interaction_id BIGINT PRIMARY KEY,table_id BIGINT NOT NULL,guild_id BIGINT NOT NULL,
            user_id BIGINT NOT NULL,created_at TIMESTAMPTZ NOT NULL DEFAULT now())""")

    async def cog_load(self):
        self.expire_tables.start()

    async def cog_unload(self):
        self.expire_tables.cancel()

    @tasks.loop(seconds=15)
    async def expire_tables(self):
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            return
        db=economy.db
        try:
            async with db.pool.acquire() as c,c.transaction():
                await self.schema(c)
                rows=await c.fetch("SELECT * FROM rc_poker_tables WHERE expires<=now() ORDER BY id LIMIT 20 FOR UPDATE")
                for row in rows:
                    if row["status"]=="waiting":
                        seats=await c.fetch("SELECT user_id,stack FROM rc_poker_seats WHERE table_id=$1 ORDER BY user_id",row["id"])
                        for seat in seats:
                            await db.payout(c,row["guild_id"],seat["user_id"],f"poker:{row['id']}:expiry:{seat['user_id']}","poker:refund",seat["stack"])
                        await c.execute("DELETE FROM rc_poker_tables WHERE id=$1",row["id"])
                    elif row["status"]=="active":
                        state=json.loads(row["hand"])
                        await self.advance(db,c,row["guild_id"],row,state,state["players"][state["turn"]],"fold",0)
        except Exception:
            logging.getLogger(__name__).exception("Poker expiration failed")

    @expire_tables.before_loop
    async def before_expire(self):
        await self.bot.wait_until_ready()

    async def run(self,i,action, *, private=False):
        await i.response.defer(ephemeral=private)
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await i.followup.send("Economy unavailable.",ephemeral=private,allowed_mentions=discord.AllowedMentions.none())
            return
        db=economy.db
        try:
            async with db.pool.acquire() as c,c.transaction():
                await self.schema(c)
                body=await action(db,c,i.guild_id,i.user.id)
        except EconomyError as exc:
            body=str(exc)
        await i.followup.send(embed=branded_embed(section="Casino", title="⭐ Poker",description=body,color=0xFFD700),ephemeral=private,allowed_mentions=discord.AllowedMentions.none())

    async def seat(self,db,c,g,u,table,op):
        if await c.fetchval("SELECT 1 FROM rc_poker_seats WHERE guild_id=$1 AND user_id=$2",g,u):
            raise EconomyError("Leave your current table first.")
        if await c.fetchval("SELECT count(*) FROM rc_poker_seats WHERE table_id=$1",table["id"])>=6:
            raise EconomyError("Table full.")
        await db.stake(c,g,u,op,"poker:buyin",table["buyin"])
        await c.execute("INSERT INTO rc_poker_seats VALUES($1,$2,$3,$4)",table["id"],g,u,table["buyin"])

    @poker.command(name="create",description="Create a six-seat poker lobby")
    async def create(self,interaction:discord.Interaction,buyin:app_commands.Range[int,100,1000000]):
        async def action(db,c,g,u):
            table=await c.fetchrow("INSERT INTO rc_poker_tables(id,guild_id,host,buyin) VALUES($1,$2,$3,$4) RETURNING *",interaction.id,g,u,buyin)
            await self.seat(db,c,g,u,table,str(interaction.id)+":buyin")
            return f"Table {table['id']} created. Buy-in: {buyin:,} RC."
        await self.run(interaction,action)

    @poker.command(name="join",description="Join a waiting poker table")
    async def join(self,interaction:discord.Interaction,table_id:str):
        async def action(db,c,g,u):
            if not table_id.isascii() or not table_id.isdecimal() or len(table_id)>19 or not 0<int(table_id)<2**63:
                raise EconomyError("Invalid table ID.")
            table=await c.fetchrow("SELECT * FROM rc_poker_tables WHERE id=$1 AND guild_id=$2 AND status='waiting' AND expires>clock_timestamp()",int(table_id),g)
            if not table:
                raise EconomyError("Waiting table not found.")
            await self.seat(db,c,g,u,table,str(interaction.id)+":buyin")
            return "Seat reserved."
        await self.run(interaction,action)

    @poker.command(name="leave",description="Leave a waiting table and recover your stack")
    async def leave(self,interaction:discord.Interaction):
        async def action(db,c,g,u):
            row=await c.fetchrow("SELECT s.*,t.status,t.host FROM rc_poker_seats s JOIN rc_poker_tables t ON t.id=s.table_id WHERE s.guild_id=$1 AND s.user_id=$2",g,u)
            if not row or row["status"]!="waiting":
                raise EconomyError("No waiting table to leave.")
            await db.payout(c,g,u,str(interaction.id)+":refund","poker:refund",row["stack"])
            await c.execute("DELETE FROM rc_poker_seats WHERE table_id=$1 AND user_id=$2",row["table_id"],u)
            successor=await c.fetchval("SELECT min(user_id) FROM rc_poker_seats WHERE table_id=$1",row["table_id"])
            if successor is None:
                await c.execute("DELETE FROM rc_poker_tables WHERE id=$1",row["table_id"])
            elif row["host"]==u:
                await c.execute("UPDATE rc_poker_tables SET host=$2 WHERE id=$1",row["table_id"],successor)
            return f"Returned {row['stack']:,} RC."
        await self.run(interaction,action)

    @poker.command(name="tables",description="List poker lobbies in this server")
    async def tables(self,interaction:discord.Interaction):
        async def action(db,c,g,u):
            rows=await c.fetch("SELECT t.id,t.buyin,count(s.user_id) AS seats FROM rc_poker_tables t JOIN rc_poker_seats s ON t.id=s.table_id WHERE t.guild_id=$1 AND t.status='waiting' GROUP BY t.id,t.buyin ORDER BY t.id LIMIT 15",g)
            return "\n".join(f"{r['id']} | {r['buyin']:,} RC | {r['seats']}/6" for r in rows) or "No waiting tables."
        await self.run(interaction,action)

    @poker.command(name="start",description="Host only: deal a hand and post blinds")
    async def start(self,interaction:discord.Interaction):
        async def action(db,c,g,u):
            table=await c.fetchrow("SELECT * FROM rc_poker_tables WHERE guild_id=$1 AND host=$2 AND status='waiting' AND expires>clock_timestamp()",g,u)
            if not table:
                raise EconomyError("No waiting table you host.")
            rows=await c.fetch("SELECT user_id,stack FROM rc_poker_seats WHERE table_id=$1 ORDER BY user_id",table["id"])
            if len(rows)<2:
                raise EconomyError("At least two players required.")
            players=[str(r["user_id"]) for r in rows]
            stacks={str(r["user_id"]):r["stack"] for r in rows}
            cards=shuffled_deck()
            hole={p:[cards.pop(),cards.pop()] for p in players}
            dealer=players.index(str(u))
            small=dealer if len(players)==2 else (dealer+1)%len(players)
            big=(small+1)%len(players)
            blind=max(2,table["buyin"]//50)
            bets={p:0 for p in players}
            for index,amount in ((small,blind//2),(big,blind)):
                p=players[index]
                bets[p]=min(stacks[p],amount)
                stacks[p]-=bets[p]
            state={"players":players,"hole":hole,"deck":cards,"community":[],"dealer":dealer,"turn":(big+1)%len(players),"street":"preflop","bets":bets,"contributions":dict(bets),"stacks":stacks,"folded":[],"blind":blind,"acted":[],"last_raise":blind,"acted_at":{}}
            await c.execute("UPDATE rc_poker_tables SET status='active',hand=$2,expires=now()+interval '90 seconds' WHERE id=$1",table["id"],json.dumps(state))
            return f"Hand dealt. Blinds: {blind//2}/{blind} RC. Use /poker cards to view your private cards."
        await self.run(interaction,action)

    async def active_hand(self,c,g,u):
        row=await c.fetchrow("SELECT t.* FROM rc_poker_tables t JOIN rc_poker_seats s ON t.id=s.table_id WHERE s.guild_id=$1 AND s.user_id=$2 AND t.status='active'",g,u)
        if not row:
            raise EconomyError("No active hand.")
        return row,json.loads(row["hand"])

    @poker.command(name="cards",description="Privately view your hole cards")
    async def cards(self,interaction:discord.Interaction):
        async def action(db,c,g,u):
            row,state=await self.active_hand(c,g,u)
            return "Your cards: "+ " ".join(card_name(x) for x in state["hole"][str(u)])
        await self.run(interaction,action,private=True)

    @poker.command(name="board",description="View the current poker hand and turn")
    async def board(self,interaction:discord.Interaction):
        async def action(db,c,g,u):
            row,state=await self.active_hand(c,g,u)
            community=" ".join(card_name(x) for x in state["community"]) or "Not dealt yet"
            return f"Street: {state['street']} | Board: {community} | Pot: {sum(state['contributions'].values()):,} RC | Turn: <@{state['players'][state['turn']]}>"
        await self.run(interaction,action)

    async def settle_hand(self,db,c,g,row,state):
        validate_chips(state,row["buyin"])
        live=[p for p in state["players"] if p not in state["folded"]]
        if len(live)==1:
            rankings={live[0]:(0,)}
        else:
            rankings={p:best_hand(state["hole"][p]+state["community"]) for p in live}
        order=state["players"][state["dealer"]+1:]+state["players"][:state["dealer"]+1]
        payouts=distribute_pots(state["contributions"],rankings,order)
        lines=[]
        for p in sorted(state["players"],key=int):
            total=state["stacks"][p]+payouts[p]
            await db.payout(c,g,int(p),f"poker:{row['id']}:settle:{p}","poker:result",total)
            await c.execute("INSERT INTO rc_poker_results VALUES($1,$2,$3,$4,$5)",row["id"],g,int(p),row["buyin"],total)
            lines.append(f"<@{p}>: {total:,} RC returned")
        await c.execute("DELETE FROM rc_poker_tables WHERE id=$1",row["id"])
        return "Hand finished.\n"+"\n".join(lines)

    @poker.command(name="act",description="Fold, check, call, raise or go all-in on your turn")
    @app_commands.choices(move=[app_commands.Choice(name=x,value=x) for x in ("fold","check","call","raise","all-in")])
    async def act(self,interaction:discord.Interaction,move:app_commands.Choice[str],amount:app_commands.Range[int,0,6000000]=0):
        async def action(db,c,g,u):
            row,s=await self.active_hand(c,g,u)
            if await c.fetchval("SELECT expires<=clock_timestamp() FROM rc_poker_tables WHERE id=$1",row["id"]):
                raise EconomyError("Turn expired; wait for automatic folding.")
            inserted=await c.fetchval("""INSERT INTO rc_poker_actions(interaction_id,table_id,guild_id,user_id)
                VALUES($1,$2,$3,$4) ON CONFLICT DO NOTHING RETURNING interaction_id""",interaction.id,row["id"],g,u)
            if inserted is None:
                raise EconomyError("This action was already processed.")
            return await self.advance(db,c,g,row,s,str(u),move.value,amount)
        await self.run(interaction,action)

    async def advance(self,db,c,g,row,s,p,m,amount):
        validate_chips(s,row["buyin"])
        if m not in ("fold","check","call","raise","all-in"):
            raise EconomyError("Unknown poker action.")
        if s["players"][s["turn"]]!=p:
            raise EconomyError("Not your turn.")
        highest=max(s["bets"].values())
        due=highest-s["bets"][p]
        stack=s["stacks"][p]
        paid=0
        last_raise=s.setdefault("last_raise",s["blind"])
        acted_at=s.setdefault("acted_at",{})
        if m=="fold":
            s["folded"].append(p)
        elif m=="check":
            if due:
                raise EconomyError("You must call or fold.")
        elif m=="call":
            paid=min(stack,due)
        elif m in ("raise","all-in"):
            paid=stack if m=="all-in" else amount
            if paid>stack or paid<=0:
                raise EconomyError("Invalid amount.")
            if paid>due:
                if p in acted_at and highest-acted_at[p]<last_raise:
                    raise EconomyError("Betting has not reopened for you.")
                if paid-due<last_raise and paid!=stack:
                    raise EconomyError(f"Minimum raise increment: {last_raise:,} RC.")
            if m=="raise" and paid<=due:
                raise EconomyError("Raise must exceed the call.")
            if paid>due and paid-due>=last_raise:
                s["last_raise"]=paid-due
                s["acted"]=[]
                acted_at.clear()
        s["stacks"][p]-=paid
        s["bets"][p]+=paid
        s["contributions"][p]+=paid
        validate_chips(s,row["buyin"])
        acted_at[p]=max(s["bets"].values())
        if p not in s["acted"]:
            s["acted"].append(p)
        while True:
            live=[x for x in s["players"] if x not in s["folded"]]
            if len(live)==1:
                return await self.settle_hand(db,c,g,row,s)
            able=[x for x in live if s["stacks"][x]>0]
            highest=max(s["bets"].values())
            pending=[x for x in able if s["bets"][x]<highest or x not in s["acted"]]
            if len(able)<=1 and all(s["bets"][x]>=highest for x in able):
                pending=[]
            if pending:
                for step in range(1,len(s["players"])+1):
                    idx=(s["turn"]+step)%len(s["players"])
                    if s["players"][idx] in pending:
                        s["turn"]=idx
                        break
                break
            if s["street"]=="river":
                return await self.settle_hand(db,c,g,row,s)
            s["deck"].pop()
            count=3 if s["street"]=="preflop" else 1
            s["community"].extend(s["deck"].pop() for _ in range(count))
            s["street"]={"preflop":"flop","flop":"turn","turn":"river"}[s["street"]]
            s["bets"]={x:0 for x in s["players"]}
            s["acted"]=[]
            s["acted_at"]={}
            s["last_raise"]=s["blind"]
            s["turn"]=s["dealer"]
        await c.execute("UPDATE rc_poker_tables SET hand=$2,expires=now()+interval '90 seconds' WHERE id=$1",row["id"],json.dumps(s))
        return f"{s['street']} | Pot: {sum(s['contributions'].values()):,} RC | Next: <@{s['players'][s['turn']]}>"

    @poker.command(name="rules",description="Read poker rules and betting instructions")
    async def rules(self,interaction:discord.Interaction):
        await interaction.response.send_message("Texas Hold'em: 2–6 players, two private cards, five community cards. Best five cards win. Blinds are based on buy-in. Use /poker act to fold, check, call, raise or go all-in. Raise amount is the total additional chips you commit, including the call. Short all-ins may not reopen betting. Turns expire after 90 seconds. Split and side pots are supported. Each table closes after one hand and remaining chips return to wallets. Fictional RC only.",ephemeral=False,allowed_mentions=discord.AllowedMentions.none())

    @poker.command(name="stats",description="View your completed poker hand statistics")
    async def stats(self,interaction:discord.Interaction):
        async def action(db,c,g,u):
            r=await c.fetchrow("SELECT count(*) AS hands,count(*) FILTER(WHERE returned>buyin) AS profitable,coalesce(sum(returned-buyin),0) AS net FROM rc_poker_results WHERE guild_id=$1 AND user_id=$2",g,u)
            return f"Hands: {r['hands']}\nProfitable hands: {r['profitable']}\nNet: {r['net']:,} RC"
        await self.run(interaction,action)

def card_name(card):
    return ("2","3","4","5","6","7","8","9","10","J","Q","K","A")[card%13]+("♠","♥","♦","♣")[card//13]

async def setup(bot):
    await bot.add_cog(Poker(bot))


