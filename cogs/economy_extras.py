import discord
from discord import app_commands
from discord.ext import commands
from utils.database import EconomyError
from utils.embeds import create_embed, error

class EconomyExtras(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def valuations(self,c,g):
        from cogs.businesses import CATALOG
        from cogs.shop import ITEMS, COLLECTIBLES
        from cogs.stocks import prices
        await c.execute("SELECT pg_advisory_xact_lock(748291032)")
        await c.execute("SELECT pg_advisory_xact_lock(748291033)")
        await c.execute("SELECT pg_advisory_xact_lock(748291034)")
        rows=await c.fetch("SELECT user_id,wallet,bank FROM rc_accounts WHERE guild_id=$1",g)
        values={r["user_id"]:{"Wallet":r["wallet"],"Bank":r["bank"],"Businesses":0,"Shares":0,"Inventory":0,"Reserved payouts":0} for r in rows}
        for r in await c.fetch("SELECT user_id,sum(amount) AS total FROM rc_pending_payouts WHERE guild_id=$1 GROUP BY user_id",g):
            if r["user_id"] in values:
                values[r["user_id"]]["Reserved payouts"]=int(r["total"])
        if await c.fetchval("SELECT to_regclass('rc_businesses') IS NOT NULL"):
            await c.execute("ALTER TABLE rc_businesses ADD COLUMN IF NOT EXISTS level INTEGER NOT NULL DEFAULT 1")
            for r in await c.fetch("SELECT user_id,kind,level FROM rc_businesses WHERE guild_id=$1",g):
                if r["user_id"] in values and r["kind"] in CATALOG:
                    p=CATALOG[r["kind"]][0]
                    values[r["user_id"]]["Businesses"]+=(p+sum(p*n//2 for n in range(1,r["level"])))//2
        if await c.fetchval("SELECT to_regclass('rc_inventory') IS NOT NULL"):
            for r in await c.fetch("SELECT user_id,item,quantity FROM rc_inventory WHERE guild_id=$1",g):
                if r["user_id"] in values and r["item"] in ITEMS:
                    values[r["user_id"]]["Inventory"]+=r["quantity"]*(ITEMS[r["item"]]//2)
        if await c.fetchval("SELECT to_regclass('rc_collectibles') IS NOT NULL"):
            for r in await c.fetch("SELECT owner_id,item,count(*) AS quantity FROM rc_collectibles WHERE guild_id=$1 AND owner_id IS NOT NULL GROUP BY owner_id,item",g):
                if r["owner_id"] in values and r["item"] in COLLECTIBLES:
                    values[r["owner_id"]]["Inventory"]+=r["quantity"]*(COLLECTIBLES[r["item"]][0]//2)
        if await c.fetchval("SELECT to_regclass('rc_shares') IS NOT NULL"):
            e=await c.fetchval("SELECT floor(extract(epoch FROM now())/3600)::bigint")
            q=await prices(c,e)
            for r in await c.fetch("SELECT user_id,ticker,quantity FROM rc_shares WHERE guild_id=$1",g):
                if r["user_id"] in values:
                    values[r["user_id"]]["Shares"]+=r["quantity"]*q.get((r["ticker"],e),0)
        return values

    @app_commands.command(description="View the richest players by estimated asset value")
    @app_commands.guild_only()
    async def leaderboard(self,interaction:discord.Interaction):
        await interaction.response.defer()
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await interaction.followup.send(embed=error("Economy unavailable."))
            return
        async with economy.db.pool.acquire() as c,c.transaction(isolation="repeatable_read"):
            values=await self.valuations(c,interaction.guild_id)
        ranked=sorted(((u,sum(v.values())) for u,v in values.items()),key=lambda x:(-x[1],x[0]))[:10]
        body="\n".join(f"{i}. <@{u}> — {n:,} RC" for i,(u,n) in enumerate(ranked,1))
        await interaction.followup.send(embed=create_embed("Asset leaderboard",body or "No accounts yet."),allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(description="View estimated net worth including owned assets")
    @app_commands.guild_only()
    async def networth(self,interaction:discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await interaction.followup.send(embed=error("Economy unavailable."),ephemeral=True)
            return
        await economy.db.balance(interaction.guild_id,interaction.user.id)
        async with economy.db.pool.acquire() as c,c.transaction(isolation="repeatable_read"):
            values=await self.valuations(c,interaction.guild_id)
        v=values[interaction.user.id]
        body="\n".join(f"{k}: {n:,} RC" for k,n in v.items())+f"\n\n**Estimated net worth: {sum(v.values()):,} RC**\nBusinesses and items use resale value. Shares use current quotes. Active game stakes and uncollected business income are excluded."
        await interaction.followup.send(embed=create_embed("Net worth",body),ephemeral=True)

    async def casino_rows(self,interaction):
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            raise EconomyError("Economy unavailable.")
        async with economy.db.pool.acquire() as conn:
            return await conn.fetch("""SELECT l.operation_id,l.kind,l.created_at,
                CASE WHEN l.wallet_delta>=0 THEN coalesce(t.amount,l.wallet_delta+coalesce(p.amount,0)) ELSE l.wallet_delta END AS amount
                FROM rc_ledger l LEFT JOIN rc_payout_totals t USING(operation_id)
                LEFT JOIN rc_pending_payouts p USING(operation_id)
                WHERE l.guild_id=$1 AND l.user_id=$2
                AND split_part(l.kind,':',1) IN ('coinflip','dice','slots','rps','rpsduel','blackjack','mines','poker','jackpot')
                ORDER BY l.created_at DESC,l.operation_id DESC""",interaction.guild_id,interaction.user.id)

    @app_commands.command(description="View casino credit flows across all games")
    @app_commands.guild_only()
    async def gamblestats(self,interaction:discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        try:
            rows=await self.casino_rows(interaction)
        except EconomyError as exc:
            await interaction.followup.send(embed=error(str(exc)),ephemeral=True)
            return
        totals={}
        for r in rows:
            game=r["kind"].split(":")[0]
            if game=="rpsduel":
                game="rps"
            stat=totals.setdefault(game,[0,0,0])
            amount=r["amount"]
            stat[0]+=max(0,-amount)
            stat[1]+=max(0,amount)
            stat[2]+=int(r["kind"].endswith(":result"))
        body="\n".join(f"**{g.title()}** | Stakes {v[0]:,} | Returns {v[1]:,} | Net flow {v[1]-v[0]:+,} RC | Result records {v[2]}" for g,v in sorted(totals.items()))
        await interaction.followup.send(embed=create_embed("Casino statistics",(body or "No casino activity.")+"\n\nNet flow includes active stakes and refunds; it is not settled profit. Older overflow payouts may be understated."),ephemeral=True)

    @app_commands.command(description="View completed casino outcomes and biggest profit")
    @app_commands.guild_only()
    async def casinoresults(self,interaction:discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await interaction.followup.send(embed=error("Economy unavailable."),ephemeral=True)
            return
        async with economy.db.pool.acquire() as c,c.transaction(isolation="repeatable_read",readonly=True):
            rows=await c.fetch("""SELECT s.kind,s.wallet_delta AS stake,
                coalesce(t.amount,r.wallet_delta+coalesce(p.amount,0)) AS returned
                FROM rc_ledger s JOIN rc_ledger r ON r.guild_id=s.guild_id AND r.user_id=s.user_id
                AND r.kind=replace(s.kind,':stake',':result')
                AND r.operation_id=replace(s.operation_id,':stake',':result')
                LEFT JOIN rc_payout_totals t ON t.operation_id=r.operation_id
                LEFT JOIN rc_pending_payouts p ON p.operation_id=r.operation_id
                WHERE s.guild_id=$1 AND s.user_id=$2 AND s.kind IN
                ('coinflip:stake','dice:stake','slots:stake','rps:stake','blackjack:stake','mines:stake')
                """,interaction.guild_id,interaction.user.id)
            results=[(r["kind"].split(":")[0],int(r["returned"]+r["stake"])) for r in rows]
            for table in ("rc_poker_results","rc_jackpot_rounds"):
                if not await c.fetchval("SELECT to_regclass($1) IS NOT NULL",table):
                    continue
                if table=="rc_poker_results":
                    extra=await c.fetch("SELECT returned-buyin AS net FROM rc_poker_results WHERE guild_id=$1 AND user_id=$2",interaction.guild_id,interaction.user.id)
                    results.extend(("poker",int(r["net"])) for r in extra)
                else:
                    extra=await c.fetch("""SELECT CASE WHEN r.winner=e.user_id THEN r.pot ELSE 0 END-e.amount AS net
                        FROM rc_jackpot_rounds r JOIN rc_jackpot_entries e ON e.round_id=r.id
                        WHERE r.guild_id=$1 AND e.user_id=$2 AND r.settled AND r.winner IS NOT NULL""",interaction.guild_id,interaction.user.id)
                    results.extend(("jackpot",int(r["net"])) for r in extra)
        from collections import Counter
        counts=Counter(g for g,n in results)
        favorite=max(counts,key=lambda g:(counts[g],g)) if counts else "None"
        net=sum(n for g,n in results)
        body=f"Completed wagered games: {len(results)}\nProfitable: {sum(n>0 for g,n in results)} | Losses: {sum(n<0 for g,n in results)} | Break-even: {sum(n==0 for g,n in results)}\nSettled net: {net:+,} RC\nBiggest profit: {max([0]+[n for g,n in results]):,} RC\nMost played: {favorite.title()}\n\nExcludes canceled rounds and free games. Break-even includes ties and zero-profit returns. Older overflow payouts may be understated."
        await interaction.followup.send(embed=create_embed("Settled casino results",body),ephemeral=True)

    @app_commands.command(description="View recent casino ledger activity")
    @app_commands.guild_only()
    async def gamehistory(self,interaction:discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        try:
            rows=await self.casino_rows(interaction)
        except EconomyError as exc:
            await interaction.followup.send(embed=error(str(exc)),ephemeral=True)
            return
        body="\n".join(f"<t:{int(r['created_at'].timestamp())}:R> | {r['kind']} | {r['amount']:+,} RC" for r in rows[:15])
        await interaction.followup.send(embed=create_embed("Casino activity",body or "No casino activity."),ephemeral=True)

async def setup(bot):
    await bot.add_cog(EconomyExtras(bot))

