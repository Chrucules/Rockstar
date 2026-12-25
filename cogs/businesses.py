import discord
from utils.embeds import branded_embed
from discord import app_commands
from discord.ext import commands
from utils.database import EconomyError
from utils.progression import record_assets

CATALOG = {"lemonade": (5000,250), "foodtruck": (15000,650), "coffee": (25000,1000), "restaurant": (100000,3500), "dealership": (250000,8000), "hotel": (500000,15000), "mall": (1500000,35000), "corporation": (5000000,100000), "technology": (25000000,400000)}

class Businesses(commands.Cog):
    business = app_commands.Group(name="business",description="Own fictional businesses",guild_only=True)
    def __init__(self,bot):
        self.bot=bot

    async def run(self,interaction,action):
        await interaction.response.defer(ephemeral=False)
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await interaction.followup.send("Economy unavailable.",ephemeral=False,allowed_mentions=discord.AllowedMentions.none())
            return
        db=economy.db
        try:
            async with db.pool.acquire() as conn, conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock(748291032)")
                await conn.execute("""CREATE TABLE IF NOT EXISTS rc_businesses (
                    guild_id BIGINT NOT NULL,user_id BIGINT NOT NULL,kind TEXT NOT NULL,
                    collected_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    PRIMARY KEY(guild_id,user_id,kind))""")
                await conn.execute("ALTER TABLE rc_businesses ADD COLUMN IF NOT EXISTS level INTEGER NOT NULL DEFAULT 1 CHECK(level BETWEEN 1 AND 5)")
                await conn.execute("ALTER TABLE rc_businesses ADD COLUMN IF NOT EXISTS nickname TEXT")
                result=await action(db,conn,interaction.guild_id,interaction.user.id)
        except EconomyError as exc:
            result=str(exc)
        await interaction.followup.send(embed=branded_embed(section="Marketplace", title="⭐ Rockstar Businesses",description=result,color=0xFFD700),ephemeral=False,allowed_mentions=discord.AllowedMentions.none())

    async def charge(self,db,conn,g,u,operation,kind,cost):
        """Spend from the locked wallet first, then the bank, in one ledger entry."""
        account=await db.account(conn,g,u)
        wallet=account["wallet"]
        bank=account["bank"]
        if wallet+bank<cost:
            raise EconomyError(
                f"Insufficient funds. Cost: {cost:,} RC | Wallet: {wallet:,} RC | "
                f"Bank: {bank:,} RC | Shortfall: {cost-wallet-bank:,} RC."
            )
        wallet_used=min(wallet,cost)
        bank_used=cost-wallet_used
        await db.change(conn,g,u,operation,kind,-wallet_used,-bank_used)
        return f"Paid from wallet: {wallet_used:,} RC | Bank: {bank_used:,} RC."

    @business.command(name="shop",description="View available businesses and daily income")
    async def shop(self,interaction:discord.Interaction):
        body="\n".join(f"**{k}** — {p:,} RC | {r:,} RC/day" for k,(p,r) in CATALOG.items())
        await interaction.response.send_message(embed=branded_embed(section="Marketplace", title="⭐ Business shop",description=body+"\n\nPurchases and upgrades use wallet funds first, then bank funds.",color=0xFFD700),ephemeral=False,allowed_mentions=discord.AllowedMentions.none())

    @business.command(name="buy",description="Purchase one business of a given type")
    @app_commands.choices(kind=[app_commands.Choice(name=k,value=k) for k in CATALOG])
    async def buy(self,interaction:discord.Interaction,kind:app_commands.Choice[str]):
        async def action(db,conn,g,u):
            k=kind.value
            row=await conn.fetchval("INSERT INTO rc_businesses(guild_id,user_id,kind) VALUES($1,$2,$3) ON CONFLICT DO NOTHING RETURNING kind",g,u,k)
            if row is None:
                raise EconomyError("You already own this business.")
            payment=await self.charge(db,conn,g,u,str(interaction.id),"business:buy",CATALOG[k][0])
            await record_assets(conn,g,u,"tycoon")
            return f"Purchased **{k}** for {CATALOG[k][0]:,} RC.\n{payment}"
        await self.run(interaction,action)

    @business.command(name="list",description="View your businesses")
    async def owned(self,interaction:discord.Interaction):
        async def action(db,conn,g,u):
            rows=await conn.fetch("SELECT kind,level,nickname FROM rc_businesses WHERE guild_id=$1 AND user_id=$2 ORDER BY kind",g,u)
            return "\n".join(f"{r['nickname'] or r['kind']} — Level {r['level']} | {CATALOG[r['kind']][1]*r['level']:,} RC/day" for r in rows) or "You own no businesses."
        await self.run(interaction,action)

    @business.command(name="collect",description="Collect accrued income, capped at seven days per business")
    async def collect(self,interaction:discord.Interaction):
        async def action(db,conn,g,u):
            rows=await conn.fetch("SELECT kind,level,floor(LEAST(604800,GREATEST(0,EXTRACT(EPOCH FROM now()-collected_at))))::bigint AS seconds FROM rc_businesses WHERE guild_id=$1 AND user_id=$2 FOR UPDATE",g,u)
            total=0
            for r in rows:
                rate=CATALOG[r['kind']][1]*r['level']
                earned=r['seconds']*rate//86400
                if earned:
                    total+=earned
                    await conn.execute("UPDATE rc_businesses SET collected_at=now()-($4::double precision*interval '1 second') WHERE guild_id=$1 AND user_id=$2 AND kind=$3",g,u,r['kind'],float(r['seconds']-earned*86400/rate))
            if not total:
                raise EconomyError("No whole credits available yet.")
            await db.payout(conn,g,u,str(interaction.id),"business:income",total)
            return f"Collected **{total:,} RC**."
        await self.run(interaction,action)

    async def lookup(self,c,g,u,k):
        row=await c.fetchrow("""SELECT *,floor(LEAST(604800,GREATEST(0,EXTRACT(EPOCH FROM now()-collected_at))))::bigint AS seconds
            FROM rc_businesses WHERE guild_id=$1 AND user_id=$2 AND kind=$3 FOR UPDATE""",g,u,k)
        if row is None:
            raise EconomyError("You do not own this business.")
        return row

    @business.command(name="upgrade",description="Upgrade a business up to level five")
    @app_commands.choices(kind=[app_commands.Choice(name=k,value=k) for k in CATALOG])
    async def upgrade(self,interaction:discord.Interaction,kind:app_commands.Choice[str]):
        async def action(db,c,g,u):
            k=kind.value
            row=await self.lookup(c,g,u,k)
            level=row["level"]
            if level>=5:
                raise EconomyError("Already at maximum level.")
            price,rate=CATALOG[k]
            cost=price*level//2
            earned=row["seconds"]*rate*level//86400
            payment=await self.charge(db,c,g,u,str(interaction.id)+":upgrade","business:upgrade",cost)
            await db.payout(c,g,u,str(interaction.id)+":income","business:income",earned)
            await c.execute("UPDATE rc_businesses SET level=level+1,collected_at=now() WHERE guild_id=$1 AND user_id=$2 AND kind=$3",g,u,k)
            return f"Upgraded {k} to level {level+1} for {cost:,} RC. Collected {earned:,} RC at the old rate. New daily income: {rate*(level+1):,} RC.\n{payment}"
        await self.run(interaction,action)

    @business.command(name="sell",description="Sell a business and collect outstanding income")
    @app_commands.choices(kind=[app_commands.Choice(name=k,value=k) for k in CATALOG])
    async def sell(self,interaction:discord.Interaction,kind:app_commands.Choice[str]):
        async def action(db,c,g,u):
            k=kind.value
            row=await self.lookup(c,g,u,k)
            price,rate=CATALOG[k]
            level=row["level"]
            value=(price+sum(price*n//2 for n in range(1,level)))//2
            earned=row["seconds"]*rate*level//86400
            await db.payout(c,g,u,str(interaction.id)+":sale","business:sell",value)
            await db.payout(c,g,u,str(interaction.id)+":income","business:income",earned)
            await c.execute("DELETE FROM rc_businesses WHERE guild_id=$1 AND user_id=$2 AND kind=$3",g,u,k)
            return f"Sold {k} for {value:,} RC and collected {earned:,} RC income."
        await self.run(interaction,action)

    @business.command(name="rename",description="Set a custom business name")
    @app_commands.choices(kind=[app_commands.Choice(name=k,value=k) for k in CATALOG])
    async def rename(self,interaction:discord.Interaction,kind:app_commands.Choice[str],name:app_commands.Range[str,1,40]):
        async def action(db,c,g,u):
            await self.lookup(c,g,u,kind.value)
            clean=discord.utils.escape_markdown(discord.utils.escape_mentions(" ".join(name.split())))
            if not clean:
                raise EconomyError("Enter a nonempty name.")
            await c.execute("UPDATE rc_businesses SET nickname=$4 WHERE guild_id=$1 AND user_id=$2 AND kind=$3",g,u,kind.value,clean)
            return f"Renamed business to {clean}."
        await self.run(interaction,action)

    @business.command(name="info",description="View business income, value and upgrade cost")
    @app_commands.choices(kind=[app_commands.Choice(name=k,value=k) for k in CATALOG])
    async def info(self,interaction:discord.Interaction,kind:app_commands.Choice[str]):
        async def action(db,c,g,u):
            k=kind.value
            price,rate=CATALOG[k]
            row=await c.fetchrow("SELECT level,nickname FROM rc_businesses WHERE guild_id=$1 AND user_id=$2 AND kind=$3",g,u,k)
            if row is None:
                return f"{k}: Purchase {price:,} RC | Base income {rate:,} RC/day."
            level=row["level"]
            value=(price+sum(price*n//2 for n in range(1,level)))//2
            upgrade=f"{price*level//2:,} RC" if level<5 else "Maximum level"
            return f"{row['nickname'] or k}\nLevel {level}/5\nIncome: {rate*level:,} RC/day\nResale: {value:,} RC\nNext upgrade: {upgrade}"
        await self.run(interaction,action)

async def setup(bot):
    await bot.add_cog(Businesses(bot))

