import hashlib
import discord
from discord import app_commands
from discord.ext import commands
from utils.database import EconomyError

STOCKS={"RST":100,"NVX":250,"AUR":75,"VTX":150,"LUX":400,"OME":50,"CRN":120,"ATL":200}

def price(ticker,epoch):
    digest=hashlib.sha256(f"rockstar:{ticker}:{epoch}".encode()).digest()
    return max(1,STOCKS[ticker]*(80+int.from_bytes(digest[:2],"big")%41)//100)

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
                body=await action(db,c,i.guild_id,i.user.id,epoch)
        except EconomyError as exc:
            body=str(exc)
        await i.followup.send(embed=discord.Embed(title="⭐ Rockstar Exchange",description=body,color=0xFFD700),ephemeral=True)

    @app_commands.command(description="View simulated stock prices")
    @app_commands.guild_only()
    async def market(self,interaction:discord.Interaction):
        async def action(db,c,g,u,e):
            return "\n".join(f"**{t}** — {price(t,e):,} RC" for t in STOCKS)
        await self.run(interaction,action)

    @app_commands.command(description="View a fictional stock")
    @app_commands.guild_only()
    @app_commands.choices(ticker=[app_commands.Choice(name=t,value=t) for t in STOCKS])
    async def stock(self,interaction:discord.Interaction,ticker:app_commands.Choice[str]):
        async def action(db,c,g,u,e):
            t=ticker.value
            return f"{t}: {price(t,e):,} RC per share. Previous hour: {price(t,e-1):,} RC."
        await self.run(interaction,action)

    async def trade(self,i,t,quantity,limit,buy):
        async def action(db,c,g,u,e):
            p=price(t,e)
            if (buy and p>limit) or (not buy and p<limit):
                raise EconomyError(f"Price changed or limit not met. Current price: {p} RC.")
            await db.account(c,g,u)
            if buy:
                await db.change(c,g,u,str(i.id),"stock:buy",-p*quantity)
                await c.execute("""INSERT INTO rc_shares VALUES($1,$2,$3,$4)
                    ON CONFLICT(guild_id,user_id,ticker) DO UPDATE SET quantity=rc_shares.quantity+EXCLUDED.quantity""",g,u,t,quantity)
            else:
                row=await c.fetchval("UPDATE rc_shares SET quantity=quantity-$4 WHERE guild_id=$1 AND user_id=$2 AND ticker=$3 AND quantity>=$4 RETURNING quantity",g,u,t,quantity)
                if row is None:
                    raise EconomyError("Insufficient shares.")
                await db.change(c,g,u,str(i.id),"stock:sell",p*quantity)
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
        async def action(db,c,g,u,e):
            rows=await c.fetch("SELECT ticker,quantity FROM rc_shares WHERE guild_id=$1 AND user_id=$2 AND quantity>0 ORDER BY ticker",g,u)
            total=sum(r["quantity"]*price(r["ticker"],e) for r in rows)
            return "\n".join(f"{r['ticker']}: {r['quantity']:,} shares" for r in rows)+f"\nMarket value: {total:,} RC"
        await self.run(interaction,action)

    @invest.command(name="history",description="View recent stock transactions")
    async def history(self,interaction:discord.Interaction):
        async def action(db,c,g,u,e):
            rows=await c.fetch("SELECT kind,wallet_delta FROM rc_ledger WHERE guild_id=$1 AND user_id=$2 AND kind IN ('stock:buy','stock:sell') ORDER BY created_at DESC LIMIT 15",g,u)
            return "\n".join(f"{r['kind']}: {r['wallet_delta']:+,} RC" for r in rows) or "No trades yet."
        await self.run(interaction,action)

async def setup(bot):
    await bot.add_cog(Stocks(bot))
