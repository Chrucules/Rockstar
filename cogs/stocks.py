import secrets
import discord
from utils.embeds import branded_embed
from discord import app_commands
from discord.ext import commands, tasks
import logging
from utils.database import EconomyError

log=logging.getLogger(__name__)

STOCKS={"RST":100,"NVX":250,"AUR":75,"VTX":150,"LUX":400,"OME":50,"CRN":120,"ATL":200}

async def prices(c,epoch):
    await c.execute("""CREATE TABLE IF NOT EXISTS rc_stock_prices (
        ticker TEXT NOT NULL,epoch BIGINT NOT NULL,price INTEGER NOT NULL CHECK(price>0),
        PRIMARY KEY(ticker,epoch))""")
    for ticker,base in STOCKS.items():
        if not await c.fetchval("SELECT price FROM rc_stock_prices WHERE ticker=$1 AND epoch=$2",ticker,epoch):
            await c.execute("INSERT INTO rc_stock_prices VALUES($1,$2,$3) ON CONFLICT DO NOTHING",ticker,epoch,max(1,base*(80+secrets.randbelow(41))//100))
    rows=await c.fetch("SELECT ticker,epoch,price FROM rc_stock_prices WHERE epoch BETWEEN $1 AND $2",epoch-1,epoch)
    return {(r["ticker"],r["epoch"]):r["price"] for r in rows}

async def migrate_basis(c):
    await c.execute("ALTER TABLE rc_shares ADD COLUMN IF NOT EXISTS cost_basis BIGINT NOT NULL DEFAULT 0")
    await c.execute("ALTER TABLE rc_shares ADD COLUMN IF NOT EXISTS basis_known BOOLEAN")
    # The old schema may have holdings with incomplete recorded acquisition
    # costs. Never present estimated legacy sale profits as exact.
    await c.execute("UPDATE rc_shares SET basis_known=(quantity=0) WHERE basis_known IS NULL")
    await c.execute("ALTER TABLE rc_shares ALTER COLUMN basis_known SET DEFAULT TRUE")
    await c.execute("ALTER TABLE rc_shares ALTER COLUMN basis_known SET NOT NULL")
    await c.execute("ALTER TABLE rc_stock_trades ADD COLUMN IF NOT EXISTS realized_profit BIGINT")

def allocated_basis(basis, holding, sold):
    if not 0 < sold <= holding or basis < 0:
        raise ValueError("Invalid share sale")
    return basis*sold//holding

def sparkline(values):
    observed=[v for v in values if v is not None]
    if not observed:
        return "·"*len(values)
    low,high=min(observed),max(observed)
    levels="▁▂▃▄▅▆▇█"
    return "".join("·" if v is None else levels[(v-low)*7//(high-low)] if high!=low else "▄" for v in values)

class Stocks(commands.Cog):
    invest=app_commands.Group(name="invest",description="Trade fictional shares",guild_only=True)
    def __init__(self,bot):
        self.bot=bot

    async def cog_load(self):
        self.snapshot_market.start()

    def cog_unload(self):
        self.snapshot_market.cancel()

    @tasks.loop(minutes=5)
    async def snapshot_market(self):
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            return
        try:
            async with economy.db.pool.acquire() as c,c.transaction():
                await c.execute("SELECT pg_advisory_xact_lock(748291034)")
                epoch=await c.fetchval("SELECT floor(extract(epoch FROM now())/3600)::bigint")
                await prices(c,epoch)
        except Exception:
            log.exception("Stock snapshot failed; will retry")

    @snapshot_market.before_loop
    async def before_snapshot(self):
        await self.bot.wait_until_ready()

    async def run(self,i,action, *, private=False):
        await i.response.defer(ephemeral=private,thinking=True)
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await i.followup.send("Economy unavailable.",ephemeral=private,allowed_mentions=discord.AllowedMentions.none())
            return
        db=economy.db
        try:
            async with db.pool.acquire() as c,c.transaction():
                await c.execute("SELECT pg_advisory_xact_lock(748291034)")
                await c.execute("""CREATE TABLE IF NOT EXISTS rc_shares (
                    guild_id BIGINT NOT NULL,user_id BIGINT NOT NULL,ticker TEXT NOT NULL,
                    quantity BIGINT NOT NULL CHECK(quantity BETWEEN 0 AND 1000000),
                    PRIMARY KEY(guild_id,user_id,ticker))""")
                epoch=await c.fetchval("SELECT floor(extract(epoch FROM now())/3600)::bigint")
                await c.execute("""CREATE TABLE IF NOT EXISTS rc_stock_trades (
                    id BIGINT PRIMARY KEY,guild_id BIGINT NOT NULL,user_id BIGINT NOT NULL,ticker TEXT NOT NULL,
                    quantity BIGINT NOT NULL,price BIGINT NOT NULL,buy BOOLEAN NOT NULL,epoch BIGINT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
                await migrate_basis(c)
                quotes=await prices(c,epoch)
                body=await action(db,c,i.guild_id,i.user.id,epoch,quotes)
        except EconomyError as exc:
            body=str(exc)
        await i.followup.send(embed=branded_embed(section="Marketplace", title="⭐ Rockstar Exchange",description=body,color=0xFFD700),ephemeral=private,allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(description="View simulated stock prices")
    @app_commands.guild_only()
    async def market(self,interaction:discord.Interaction):
        async def action(db,c,g,u,e,quotes):
            return "\n".join(f"**{t}** — {quotes[t,e]:,} RC" for t in STOCKS)
        await self.run(interaction,action)

    @app_commands.command(description="View a fictional stock")
    @app_commands.guild_only()
    @app_commands.choices(ticker=[app_commands.Choice(name=t,value=t) for t in STOCKS])
    async def stock(self,interaction:discord.Interaction,ticker:app_commands.Choice[str]):
        async def action(db,c,g,u,e,quotes):
            t=ticker.value
            previous=quotes.get((t,e-1))
            return f"{t}: {quotes[t,e]:,} RC per share. "+(f"Previous hour: {previous:,} RC." if previous is not None else "Previous hour not recorded.")
        await self.run(interaction,action)

    async def trade(self,i,t,quantity,limit,buy,expected_epoch=None):
        async def action(db,c,g,u,e,quotes):
            p=quotes[t,e]
            if expected_epoch is not None and expected_epoch!=e:
                raise EconomyError("Quote expired. Request a new quote.")
            if (buy and p>limit) or (not buy and p<limit):
                raise EconomyError(f"Price changed or limit not met. Current price: {p} RC.")
            await db.account(c,g,u)
            realized=None
            if buy:
                held=await c.fetchval("SELECT quantity FROM rc_shares WHERE guild_id=$1 AND user_id=$2 AND ticker=$3",g,u,t) or 0
                if held+quantity>1000000:
                    raise EconomyError("Share holding limit exceeded.")
                await db.change(c,g,u,str(i.id),"stock:buy",-p*quantity)
                await c.execute("""INSERT INTO rc_shares(guild_id,user_id,ticker,quantity,cost_basis) VALUES($1,$2,$3,$4,$5)
                    ON CONFLICT(guild_id,user_id,ticker) DO UPDATE SET quantity=rc_shares.quantity+EXCLUDED.quantity,cost_basis=rc_shares.cost_basis+EXCLUDED.cost_basis,basis_known=CASE WHEN rc_shares.quantity=0 THEN TRUE ELSE rc_shares.basis_known END""",g,u,t,quantity,p*quantity)
            else:
                row=await c.fetchrow("SELECT quantity,cost_basis,basis_known FROM rc_shares WHERE guild_id=$1 AND user_id=$2 AND ticker=$3 FOR UPDATE",g,u,t)
                if row is None or row["quantity"]<quantity:
                    raise EconomyError("Insufficient shares.")
                basis=allocated_basis(row["cost_basis"],row["quantity"],quantity)
                if row["basis_known"]:
                    realized=p*quantity-basis
                await c.execute("""UPDATE rc_shares SET cost_basis=cost_basis-$5,quantity=quantity-$4,
                    basis_known=CASE WHEN quantity=$4 THEN TRUE ELSE basis_known END
                    WHERE guild_id=$1 AND user_id=$2 AND ticker=$3""",g,u,t,quantity,basis)
                await db.payout(c,g,u,str(i.id),"stock:sell",p*quantity)
            await c.execute("INSERT INTO rc_stock_trades(id,guild_id,user_id,ticker,quantity,price,buy,epoch,realized_profit) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)",i.id,g,u,t,quantity,p,buy,e,realized)
            result=f"{'Bought' if buy else 'Sold'} {quantity:,} {t} shares at {p:,} RC each."
            if not buy:
                result+=f" Realized P/L: {realized:+,} RC." if realized is not None else " Profit unknown: legacy acquisition cost not verified."
            return result
        await self.run(i,action)

    @invest.command(name="buy",description="Buy shares at or below your maximum price")
    @app_commands.choices(ticker=[app_commands.Choice(name=t,value=t) for t in STOCKS])
    async def buy(self,interaction:discord.Interaction,ticker:app_commands.Choice[str],quantity:app_commands.Range[int,1,100000],max_price:app_commands.Range[int,1,1000000]):
        await self.trade(interaction,ticker.value,quantity,max_price,True)

    @invest.command(name="sell",description="Sell shares at or above your minimum price")
    @app_commands.choices(ticker=[app_commands.Choice(name=t,value=t) for t in STOCKS])
    async def sell(self,interaction:discord.Interaction,ticker:app_commands.Choice[str],quantity:app_commands.Range[int,1,100000],min_price:app_commands.Range[int,1,1000000]):
        await self.trade(interaction,ticker.value,quantity,min_price,False)

    @app_commands.command(description="View your fictional share portfolio")
    @app_commands.guild_only()
    async def portfolio(self,interaction:discord.Interaction):
        async def action(db,c,g,u,e,quotes):
            rows=await c.fetch("SELECT ticker,quantity,cost_basis,basis_known FROM rc_shares WHERE guild_id=$1 AND user_id=$2 AND quantity>0 ORDER BY ticker",g,u)
            total=sum(r["quantity"]*quotes[r["ticker"],e] for r in rows)
            known=[r for r in rows if r["basis_known"]]
            basis=sum(r["cost_basis"] for r in known)
            unrealized=sum(r["quantity"]*quotes[r["ticker"],e]-r["cost_basis"] for r in known)
            sales=await c.fetchrow("""SELECT coalesce(sum(realized_profit),0) AS profit,
                count(*) FILTER (WHERE realized_profit IS NULL) AS unknown
                FROM rc_stock_trades WHERE guild_id=$1 AND user_id=$2 AND NOT buy""",g,u)
            lines=[f"{r['ticker']}: {r['quantity']:,} shares · {r['quantity']*quotes[r['ticker'],e]:,} RC" for r in rows]
            lines += [f"Market value: {total:,} RC",f"Verified cost basis: {basis:,} RC",
                      f"Unrealized P/L (verified holdings): {unrealized:+,} RC",
                      f"Recorded realized P/L: {int(sales['profit']):+,} RC"]
            if len(known)!=len(rows) or sales["unknown"]:
                lines.append(f"Unverified legacy holdings: {len(rows)-len(known)} types; unverified sales: {sales['unknown']}. Excluded from P/L.")
            return "\n".join(lines)
        await self.run(interaction,action)

    @invest.command(name="quote",description="Request an exact-price trade confirmation")
    @app_commands.choices(ticker=[app_commands.Choice(name=t,value=t) for t in STOCKS])
    async def quote(self,interaction:discord.Interaction,ticker:app_commands.Choice[str],quantity:app_commands.Range[int,1,100000],buy:bool):
        await interaction.response.defer(ephemeral=True)
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await interaction.followup.send("Economy unavailable.",ephemeral=True)
            return
        async with economy.db.pool.acquire() as c,c.transaction():
            await c.execute("SELECT pg_advisory_xact_lock(748291034)")
            e=await c.fetchval("SELECT floor(extract(epoch FROM now())/3600)::bigint")
            q=await prices(c,e)
        t=ticker.value
        p=q[t,e]
        view=discord.ui.View(timeout=60)
        button=discord.ui.Button(label="Confirm trade",style=discord.ButtonStyle.success)
        async def confirm(i):
            if i.user.id!=interaction.user.id or i.guild_id!=interaction.guild_id:
                await i.response.send_message("Not your quote.",ephemeral=True)
                return
            if button.disabled:
                await i.response.send_message("Quote already used.",ephemeral=True)
                return
            button.disabled=True
            view.stop()
            await self.trade(i,t,quantity,p,buy,e)
        button.callback=confirm
        view.add_item(button)
        await interaction.followup.send(f"{'Buy' if buy else 'Sell'} {quantity:,} {t} at {p:,} RC each. Total {p*quantity:,} RC. Confirm within 60 seconds and before the next hourly quote.",view=view,ephemeral=True)

    @invest.command(name="history",description="View recent stock transactions")
    async def history(self,interaction:discord.Interaction):
        async def action(db,c,g,u,e,quotes):
            rows=await c.fetch("SELECT ticker,quantity,price,buy,realized_profit FROM rc_stock_trades WHERE guild_id=$1 AND user_id=$2 ORDER BY created_at DESC LIMIT 15",g,u)
            return "\n".join(f"{'Buy' if r['buy'] else 'Sell'} {r['quantity']:,} {r['ticker']} @ {r['price']:,} RC"+(f" | P/L {r['realized_profit']:+,}" if r["realized_profit"] is not None else "" if r["buy"] else " | P/L unknown") for r in rows) or "No trades yet."
        await self.run(interaction,action,private=True)

    @invest.command(name="chart",description="View up to seven days of recorded fictional hourly stock prices")
    @app_commands.choices(ticker=[app_commands.Choice(name=t,value=t) for t in STOCKS])
    async def chart(self,interaction:discord.Interaction,ticker:app_commands.Choice[str],hours:app_commands.Range[int,2,168]=24):
        async def action(db,c,g,u,e,quotes):
            rows=await c.fetch("SELECT epoch,price FROM rc_stock_prices WHERE ticker=$1 AND epoch BETWEEN $2 AND $3 ORDER BY epoch",ticker.value,e-hours+1,e)
            recorded={r["epoch"]:r["price"] for r in rows}
            series=[recorded.get(hour) for hour in range(e-hours+1,e+1)]
            values=list(recorded.values())
            lines=[f"**{ticker.value} · Last {hours} hourly quotes**",
                   "```"+sparkline(series)+"```",
                   f"Current: {quotes[ticker.value,e]:,} RC | Low: {min(values):,} | High: {max(values):,}",
                   f"Recorded: {len(values)}/{hours} hours. Dots represent missing quotes; no historic prices are invented.",
                   f"From <t:{(e-hours+1)*3600}:f> to <t:{e*3600}:f>.",
                   "Recent recorded quotes:"]
            lines += [f"<t:{h*3600}:f> — {p:,} RC" for h,p in list(recorded.items())[-8:]]
            return "\n".join(lines)
        await self.run(interaction,action)

    @app_commands.command(description="View simulated hourly market movements")
    @app_commands.guild_only()
    async def marketnews(self,interaction:discord.Interaction):
        async def action(db,c,g,u,e,quotes):
            changes={t:(quotes[t,e]/quotes[t,e-1]-1)*100 for t in STOCKS if (t,e-1) in quotes}
            moves=sorted(STOCKS,key=lambda t:abs(changes.get(t,0)),reverse=True)
            return "\n".join(f"{t}: {quotes[t,e]:,} RC "+(f"({changes[t]:+.1f}%)" if t in changes else "(no previous hourly quote)") for t in moves)+"\nSimulated market only; no real-world news."
        await self.run(interaction,action)

async def setup(bot):
    await bot.add_cog(Stocks(bot))

