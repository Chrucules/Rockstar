import discord
from discord import app_commands
from discord.ext import commands
from utils.database import EconomyError
from utils.embeds import section_helpers
create_embed, success, error, info = section_helpers("Economy")
from utils.casino_stats import settled_stats,recent_outcomes,credit_flows,summary,game_case,display_game

class EconomyExtras(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def valuation_snapshot(self,db,g):
        from cogs.stocks import prices
        # Generate a stable quote outside the repeatable-read snapshot. The
        # valuation itself does not mutate the stock market, assets or schema.
        async with db.pool.acquire() as c:
            async with c.transaction():
                await c.execute("SELECT pg_advisory_xact_lock(748291034)")
                epoch=await c.fetchval("SELECT floor(extract(epoch FROM now())/3600)::bigint")
                quotes=await prices(c,epoch)
            async with c.transaction(isolation="repeatable_read",readonly=True):
                return await self.valuations(c,g,epoch,quotes)

    async def valuations(self,c,g,epoch,quotes):
        from cogs.businesses import CATALOG
        from cogs.shop import ITEMS, COLLECTIBLES
        rows=await c.fetch("SELECT user_id,wallet,bank FROM rc_accounts WHERE guild_id=$1",g)
        values={r["user_id"]:{"Wallet":r["wallet"],"Bank":r["bank"],"Businesses":0,"Shares":0,"Inventory":0,"Reserved payouts":0} for r in rows}
        for r in await c.fetch("SELECT user_id,sum(amount) AS total FROM rc_pending_payouts WHERE guild_id=$1 GROUP BY user_id",g):
            if r["user_id"] in values:
                values[r["user_id"]]["Reserved payouts"]=int(r["total"])
        if await c.fetchval("SELECT to_regclass('rc_businesses') IS NOT NULL"):
            for r in await c.fetch("""SELECT user_id,kind,coalesce((to_jsonb(b)->>'level')::integer,1) AS level
                FROM rc_businesses b WHERE guild_id=$1""",g):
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
            for r in await c.fetch("SELECT user_id,ticker,quantity FROM rc_shares WHERE guild_id=$1",g):
                if r["user_id"] in values:
                    values[r["user_id"]]["Shares"]+=r["quantity"]*quotes.get((r["ticker"],epoch),0)
        return values

    @app_commands.command(description="View the richest players by estimated asset value")
    @app_commands.guild_only()
    async def leaderboard(self,interaction:discord.Interaction):
        await interaction.response.defer()
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await interaction.followup.send(embed=error("Economy unavailable."))
            return
        values=await self.valuation_snapshot(economy.db,interaction.guild_id)
        ranked=sorted(((u,sum(v.values())) for u,v in values.items()),key=lambda x:(-x[1],x[0]))[:10]
        body="\n".join(f"{i}. <@{u}> — {n:,} RC" for i,(u,n) in enumerate(ranked,1))
        await interaction.followup.send(embed=create_embed("Asset leaderboard",body or "No accounts yet."),allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(description="View estimated net worth including owned assets")
    @app_commands.guild_only()
    async def networth(self,interaction:discord.Interaction):
        await interaction.response.defer(ephemeral=False)
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await interaction.followup.send(embed=error("Economy unavailable."),ephemeral=False,allowed_mentions=discord.AllowedMentions.none())
            return
        await economy.db.balance(interaction.guild_id,interaction.user.id)
        values=await self.valuation_snapshot(economy.db,interaction.guild_id)
        v=values[interaction.user.id]
        body="\n".join(f"{k}: {n:,} RC" for k,n in v.items())+f"\n\n**Estimated net worth: {sum(v.values()):,} RC**\nBusinesses and items use resale value. Shares use the hourly quote captured before valuation. Active game stakes and uncollected business income are excluded."
        await interaction.followup.send(embed=create_embed("Net worth",body),ephemeral=False,allowed_mentions=discord.AllowedMentions.none())

    async def casino_rows(self,interaction):
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            raise EconomyError("Economy unavailable.")
        async with economy.db.pool.acquire() as conn:
            return await conn.fetch(f"""SELECT l.operation_id,{game_case('l')} AS game,
                CASE WHEN l.operation_id LIKE 'rps:%:refund:%' THEN 'rps:refund' ELSE l.kind END AS kind,l.created_at,
                CASE WHEN l.wallet_delta+l.bank_delta>=0 THEN coalesce(t.amount,l.wallet_delta+l.bank_delta+coalesce(p.amount,0)) ELSE l.wallet_delta+l.bank_delta END AS amount
                FROM rc_ledger l LEFT JOIN rc_payout_totals t USING(operation_id)
                LEFT JOIN rc_pending_payouts p USING(operation_id)
                WHERE l.guild_id=$1 AND l.user_id=$2
                AND split_part(l.kind,':',1) IN ('coinflip','dice','slots','rps','rpsduel','blackjack','mines','poker','jackpot')
                ORDER BY l.created_at DESC,l.operation_id DESC LIMIT 15""",interaction.guild_id,interaction.user.id)

    @app_commands.command(description="View casino credit flows and completed rounds by game")
    @app_commands.guild_only()
    async def gamblestats(self,interaction:discord.Interaction):
        await interaction.response.defer(ephemeral=False)
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await interaction.followup.send(embed=error("Economy unavailable."),ephemeral=False,allowed_mentions=discord.AllowedMentions.none())
            return
        async with economy.db.pool.acquire() as c,c.transaction(isolation="repeatable_read",readonly=True):
            flow=await credit_flows(c,interaction.guild_id,interaction.user.id)
            settled=await settled_stats(c,interaction.guild_id,interaction.user.id)
        complete={r["game"]:r for r in settled}
        lines=[]
        for row in flow:
            game=row["game"]
            results=complete.get(game)
            staked,returned,refunds=(int(row[k]) for k in ("stakes","returns","refunds"))
            lines.append(f"**{display_game(game)}** · {results['played'] if results else 0} completed\n"
                f"Stakes {staked:,} | Returns {returned:,} | Refunds {refunds:,} RC\n"
                f"Settled net: {int(results['net']) if results else 0:+,} RC"
                + (f" · {results['wins']} profit / {results['losses']} loss / {results['even']} even" if results else ""))
        body="\n\n".join(lines) or "No wagered casino activity."
        body+="\n\nCredit flows include active stakes and refunds. Settled results exclude cancelled and free games. Legacy overflow records may be incomplete."
        await interaction.followup.send(embed=create_embed("Casino statistics",body),ephemeral=False,allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(description="View completed casino outcomes and recent settled results")
    @app_commands.guild_only()
    async def casinoresults(self,interaction:discord.Interaction,recent:bool=False):
        await interaction.response.defer(ephemeral=False)
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await interaction.followup.send(embed=error("Economy unavailable."),ephemeral=False,allowed_mentions=discord.AllowedMentions.none())
            return
        async with economy.db.pool.acquire() as c,c.transaction(isolation="repeatable_read",readonly=True):
            rows=await settled_stats(c,interaction.guild_id,interaction.user.id)
            history=await recent_outcomes(c,interaction.guild_id,interaction.user.id) if recent else []
        v=summary(rows)
        ratio=v["wins"]/v["played"] if v["played"] else 0
        body=(f"Completed wagered games: {v['played']:,}\n"
              f"Profitable: {v['wins']:,} | Losses: {v['losses']:,} | Break-even: {v['even']:,}\n"
              f"Profitable rounds: {ratio:.1%}\n"
              f"Settled stakes: {v['stakes']:,} RC | Returns: {v['returns']:,} RC\n"
              f"Settled net: {v['net']:+,} RC\nBiggest profit: {v['biggest_win']:,} RC | Biggest loss: {v['biggest_loss']:,} RC\n"
              f"Most played: {display_game(v['favorite'])}")
        if recent:
            body+="\n\n**Recent settled outcomes**\n"+("\n".join(
                f"{display_game(r['game'])} · {r['stake']:,} wagered · {r['returned']-r['stake']:+,} RC net"+(f" <t:{int(r['ended_at'].timestamp())}:R>" if r["ended_at"] else "")
                for r in history) or "None recorded.")
        body+="\n\nExcludes refunds, canceled rounds and free games. Legacy overflow records may be incomplete."
        await interaction.followup.send(embed=create_embed("Settled casino results",body),ephemeral=False,allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(description="View recent casino ledger activity")
    @app_commands.guild_only()
    async def gamehistory(self,interaction:discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        try:
            rows=await self.casino_rows(interaction)
        except EconomyError as exc:
            await interaction.followup.send(embed=error(str(exc)),ephemeral=True)
            return
        body="\n".join(f"<t:{int(r['created_at'].timestamp())}:R> | {display_game(r['game'])} · {r['kind'].split(':',1)[-1]} | {r['amount']:+,} RC" for r in rows[:15])
        await interaction.followup.send(embed=create_embed("Casino activity",body or "No casino activity."),ephemeral=True)

async def setup(bot):
    await bot.add_cog(EconomyExtras(bot))


