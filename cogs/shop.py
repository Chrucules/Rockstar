import discord
from discord import app_commands
from discord.ext import commands
from utils.database import EconomyError

ITEMS={"ring":5000,"watch":15000,"motorcycle":50000,"supercar":250000,"mansion":1000000,"yacht":5000000,"jet":15000000,"crown":50000000}

class Shop(commands.Cog):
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
            async with db.pool.acquire() as conn, conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock(748291033)")
                await conn.execute("""CREATE TABLE IF NOT EXISTS rc_inventory (
                    guild_id BIGINT NOT NULL,user_id BIGINT NOT NULL,item TEXT NOT NULL,
                    quantity BIGINT NOT NULL CHECK(quantity BETWEEN 0 AND 1000000),
                    PRIMARY KEY(guild_id,user_id,item))""")
                result=await action(db,conn,i.guild_id,i.user.id)
        except EconomyError as exc:
            result=str(exc)
        await i.followup.send(embed=discord.Embed(title="⭐ Rockstar Shop",description=result,color=0xFFD700),ephemeral=True)

    @app_commands.command(description="Browse fictional luxury items")
    async def shop(self,interaction:discord.Interaction):
        await interaction.response.send_message(embed=discord.Embed(title="⭐ Rockstar Shop",description="\n".join(f"{k}: {v:,} RC" for k,v in ITEMS.items()),color=0xFFD700),ephemeral=True)

    @app_commands.command(description="Purchase a fictional item")
    @app_commands.guild_only()
    @app_commands.choices(item=[app_commands.Choice(name=k,value=k) for k in ITEMS])
    async def buy(self,interaction:discord.Interaction,item:app_commands.Choice[str]):
        async def action(db,c,g,u):
            k=item.value
            await db.change(c,g,u,str(interaction.id),"shop:buy",-ITEMS[k])
            await c.execute("""INSERT INTO rc_inventory VALUES($1,$2,$3,1)
                ON CONFLICT(guild_id,user_id,item) DO UPDATE SET quantity=rc_inventory.quantity+1""",g,u,k)
            return f"Purchased {k}."
        await self.run(interaction,action)

    @app_commands.command(description="Sell a fictional item for half its purchase price")
    @app_commands.guild_only()
    @app_commands.choices(item=[app_commands.Choice(name=k,value=k) for k in ITEMS])
    async def sell(self,interaction:discord.Interaction,item:app_commands.Choice[str]):
        async def action(db,c,g,u):
            k=item.value
            row=await c.fetchval("UPDATE rc_inventory SET quantity=quantity-1 WHERE guild_id=$1 AND user_id=$2 AND item=$3 AND quantity>0 RETURNING quantity",g,u,k)
            if row is None:
                raise EconomyError("You do not own this item.")
            await db.change(c,g,u,str(interaction.id),"shop:sell",ITEMS[k]//2)
            return f"Sold {k} for {ITEMS[k]//2:,} RC."
        await self.run(interaction,action)

    @app_commands.command(description="View your fictional items")
    @app_commands.guild_only()
    async def inventory(self,interaction:discord.Interaction):
        async def action(db,c,g,u):
            rows=await c.fetch("SELECT item,quantity FROM rc_inventory WHERE guild_id=$1 AND user_id=$2 AND quantity>0 ORDER BY item",g,u)
            return "\n".join(f"{r['item']} × {r['quantity']}" for r in rows) or "Inventory empty."
        await self.run(interaction,action)

    @app_commands.command(description="View an item's price")
    @app_commands.choices(item=[app_commands.Choice(name=k,value=k) for k in ITEMS])
    async def iteminfo(self,interaction:discord.Interaction,item:app_commands.Choice[str]):
        p=ITEMS[item.value]
        await interaction.response.send_message(f"{item.value}: purchase {p:,} RC; resale {p//2:,} RC.",ephemeral=True)

    @app_commands.command(description="Gift one fictional item to another member")
    @app_commands.guild_only()
    @app_commands.choices(item=[app_commands.Choice(name=k,value=k) for k in ITEMS])
    async def gift(self,interaction:discord.Interaction,member:discord.Member,item:app_commands.Choice[str]):
        async def action(db,c,g,u):
            if member.bot or member.id==u:
                raise EconomyError("Choose another human member.")
            k=item.value
            await db.change(c,g,u,str(interaction.id),"gift:send",0)
            row=await c.fetchval("UPDATE rc_inventory SET quantity=quantity-1 WHERE guild_id=$1 AND user_id=$2 AND item=$3 AND quantity>0 RETURNING quantity",g,u,k)
            if row is None:
                raise EconomyError("You do not own this item.")
            await c.execute("""INSERT INTO rc_inventory VALUES($1,$2,$3,1)
                ON CONFLICT(guild_id,user_id,item) DO UPDATE SET quantity=rc_inventory.quantity+1""",g,member.id,k)
            return f"Gifted {k} to {member.display_name}."
        await self.run(interaction,action)

    @app_commands.command(description="View your luxury collection progress")
    @app_commands.guild_only()
    async def collection(self,interaction:discord.Interaction):
        async def action(db,c,g,u):
            rows=await c.fetch("SELECT item FROM rc_inventory WHERE guild_id=$1 AND user_id=$2 AND quantity>0",g,u)
            owned={r["item"] for r in rows}
            return f"Collected {len(owned.intersection(ITEMS))}/{len(ITEMS)} items.\n"+"\n".join(("✓ " if k in owned else "○ ")+k for k in ITEMS)
        await self.run(interaction,action)

async def setup(bot):
    await bot.add_cog(Shop(bot))
