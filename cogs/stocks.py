import secrets
import discord
from discord import app_commands
from discord.ext import commands
from utils.database import EconomyError

STOCKS={"RST":100,"NVX":250,"AUR":75,"VTX":150,"LUX":400,"OME":50,"CRN":120,"ATL":200}

async def prices(c,epoch):
    await c.execute("""CREATE TABLE IF NOT EXISTS rc_stock_prices (
        ticker TEXT NOT NULL,epoch BIGINT NOT NULL,price INTEGER NOT NULL CHECK(price>0),
        PRIMARY KEY(ticker,epoch))""")
    for ticker,base in STOCKS.items():
        for hour in (epoch-1,epoch):
            if not await c.fetchval("SELECT price FROM rc_stock_prices WHERE ticker=$1 AND epoch=$2",ticker,hour):
                await c.execute("INSERT INTO rc_stock_prices VALUES($1,$2,$3) ON CONFLICT DO NOTHING",ticker,hour,max(1,base*(80+secrets.randbelow(41))//100))
    rows=await c.fetch("SELECT ticker,epoch,price FROM rc_stock_prices WHERE epoch BETWEEN $1 AND $2",epoch-1,epoch)
    return {(r["ticker"],r["epoch"]):r["price"] for r in rows}

class Stocks(commands.Cog):
    invest=app_commands.Group(name="invest",description="Trade fictional shares",guild_only=True)
    def __init__(self,bot):
        self.bot=bot

    async def run(self,i,action):
        await i.response.defer(ephemeral=True)
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await i.followup.send("Economy unavailable.",ephemeral=True)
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
                await c.execute("ALTER TABLE rc_shares ADD COLUMN IF NOT EXISTS cost_basis BIGINT NOT NULL DEFAULT 0")
                quotes=await prices(c,epoch)
                body=await action(db,c,i.guild_id,i.user.id,epoch,quotes)
        except EconomyError as exc:
            body=str(exc)
        await i.followup.send(embed=discord.Embed(title="⭐ Rockstar Exchange",description=body,color=0xFFD700),ephemeral=True)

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
            return f"{t}: {quotes[t,e]:,} RC per share. Previous hour: {quotes[t,e-1]:,} RC."
        await self.run(interaction,action)

    async def trade(self,i,t,quantity,limit,buy,expected_epoch=None):
        async def action(db,c,g,u,e,quotes):
            p=quotes[t,e]
            if expected_epoch is not None and expected_epoch!=e:
                raise EconomyError("Quote expired. Request a new quote.")
            if (buy and p>limit) or (not buy and p<limit):
                raise EconomyError(f"Price changed or limit not met. Current price: {p} RC.")
            await db.account(c,g,u)
            if buy:
                held=await c.fetchval("SELECT quantity FROM rc_shares WHERE guild_id=$1 AND user_id=$2 AND ticker=$3",g,u,t) or 0
                if held+quantity>1000000:
                    raise EconomyError("Share holding limit exceeded.")
                await db.change(c,g,u,str(i.id),"stock:buy",-p*quantity)
                await c.execute("""INSERT INTO rc_shares(guild_id,user_id,ticker,quantity,cost_basis) VALUES($1,$2,$3,$4,$5)
                    ON CONFLICT(guild_id,user_id,ticker) DO UPDATE SET quantity=rc_shares.quantity+EXCLUDED.quantity,cost_basis=rc_shares.cost_basis+EXCLUDED.cost_basis""",g,u,t,quantity,p*quantity)
            else:
                row=await c.fetchval("UPDATE rc_shares SET cost_basis=cost_basis-cost_basis*$4/quantity,quantity=quantity-$4 WHERE guild_id=$1 AND user_id=$2 AND ticker=$3 AND quantity>=$4 AND quantity>0 RETURNING quantity",g,u,t,quantity)
                if row is None:
                    raise EconomyError("Insufficient shares.")
                await db.payout(c,g,u,str(i.id),"stock:sell",p*quantity)
            await c.execute("INSERT INTO rc_stock_trades(id,guild_id,user_id,ticker,quantity,price,buy,epoch) VALUES($1,$2,$3,$4,$5,$6,$7,$8)",i.id,g,u,t,quantity,p,buy,e)
            return f"{'Bought' if buy else 'Sold'} {quantity:,} {t} shares at {p:,} RC each."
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
            rows=await c.fetch("SELECT ticker,quantity,cost_basis FROM rc_shares WHERE guild_id=$1 AND user_id=$2 AND quantity>0 ORDER BY ticker",g,u)
            total=sum(r["quantity"]*quotes[r["ticker"],e] for r in rows)
            return "\n".join(f"{r['ticker']}: {r['quantity']:,} shares" for r in rows)+f"\nMarket value: {total:,} RC\nRecorded cost basis: {sum(r['cost_basis'] for r in rows):,} RC (legacy holdings may lack basis)\nEstimated unrealized P/L: {total-sum(r['cost_basis'] for r in rows):+,} RC"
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
            rows=await c.fetch("SELECT ticker,quantity,price,buy FROM rc_stock_trades WHERE guild_id=$1 AND user_id=$2 ORDER BY created_at DESC LIMIT 15",g,u)
            return "\n".join(f"{'Buy' if r['buy'] else 'Sell'} {r['quantity']:,} {r['ticker']} @ {r['price']:,} RC" for r in rows) or "No trades yet."
        await self.run(interaction,action)

    @app_commands.command(description="View simulated hourly market movements")
    @app_commands.guild_only()
    async def marketnews(self,interaction:discord.Interaction):
        async def action(db,c,g,u,e,quotes):
            moves=sorted(STOCKS,key=lambda t:abs(quotes[t,e]/quotes[t,e-1]-1),reverse=True)
            return "\n".join(f"{t}: {quotes[t,e]:,} RC ({(quotes[t,e]/quotes[t,e-1]-1)*100:+.1f}%)" for t in moves)+"\nSimulated market only; no real-world news."
        await self.run(interaction,action)

async def setup(bot):
    await bot.add_cog(Stocks(bot))
