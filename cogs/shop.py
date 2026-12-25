import discord
from utils.embeds import branded_embed
from discord import app_commands
from discord.ext import commands

from utils.database import EconomyError
from utils.progression import record_assets

# Existing prices and SKUs remain unchanged.
ITEMS = {"ring": 5000, "watch": 15000, "motorcycle": 50000,
         "supercar": 250000, "mansion": 1000000, "yacht": 5000000,
         "jet": 15000000, "crown": 50000000}
RARITIES = dict(zip(ITEMS, ("Common", "Uncommon", "Uncommon", "Rare",
                           "Epic", "Epic", "Legendary", "Legendary")))
# Price and lifetime issuance cap per Discord server. Retired serials
# are never reissued, even when an owner sells a collectible to the shop.
COLLECTIBLES = {"gold_record": (100000, 100),
                "platinum_record": (1000000, 25),
                "founders_star": (10000000, 10)}
PRICE = {**ITEMS, **{k: v[0] for k, v in COLLECTIBLES.items()}}
CHOICES = [app_commands.Choice(name=k.replace("_", " ").title(), value=k) for k in PRICE]
SHOP_LOCK = 748291033

SCHEMA = """
CREATE TABLE IF NOT EXISTS rc_inventory (
    guild_id BIGINT NOT NULL,user_id BIGINT NOT NULL,item TEXT NOT NULL,
    quantity BIGINT NOT NULL CHECK(quantity BETWEEN 0 AND 1000000),
    PRIMARY KEY(guild_id,user_id,item));
CREATE TABLE IF NOT EXISTS rc_collectibles (
    guild_id BIGINT NOT NULL,item TEXT NOT NULL,serial INTEGER NOT NULL CHECK(serial>0),
    owner_id BIGINT, PRIMARY KEY(guild_id,item,serial));
CREATE INDEX IF NOT EXISTS rc_collectibles_owner ON rc_collectibles(guild_id,owner_id);
CREATE TABLE IF NOT EXISTS rc_item_trades (
    id BIGINT PRIMARY KEY,guild_id BIGINT NOT NULL,seller BIGINT NOT NULL,buyer BIGINT NOT NULL,
    item TEXT NOT NULL,serial INTEGER NOT NULL DEFAULT 0 CHECK(serial>=0),
    price BIGINT NOT NULL CHECK(price BETWEEN 1 AND 1000000000),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL DEFAULT now()+interval '15 minutes',
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','accepted','canceled')),
    CHECK(seller<>buyer));
CREATE INDEX IF NOT EXISTS rc_item_trades_seller ON rc_item_trades(guild_id,seller,status);
CREATE INDEX IF NOT EXISTS rc_item_trades_buyer ON rc_item_trades(guild_id,buyer,status);
"""

def item_label(item, serial=0):
    return item.replace("_", " ").title() + (f" #{serial:03d}" if serial else "")

def rarity(item):
    return "Limited" if item in COLLECTIBLES else RARITIES[item]

def validate_serial(item, serial):
    if item not in PRICE:
        raise EconomyError("Unknown item.")
    if item in COLLECTIBLES:
        if not 1 <= serial <= COLLECTIBLES[item][1]:
            raise EconomyError("Supply the collectible serial shown in your inventory.")
    elif serial != 0:
        raise EconomyError("Regular items do not have serial numbers.")

async def available(c, g, u, item, serial):
    """Called only under SHOP_LOCK. Pending offers reserve ownership."""
    validate_serial(item, serial)
    reserved = await c.fetchval("""SELECT count(*) FROM rc_item_trades
        WHERE guild_id=$1 AND seller=$2 AND item=$3 AND serial=$4
          AND status='pending' AND expires_at>now()""", g, u, item, serial)
    if serial:
        owner = await c.fetchval("SELECT owner_id FROM rc_collectibles WHERE guild_id=$1 AND item=$2 AND serial=$3", g, item, serial)
        quantity = int(owner == u)
    else:
        quantity = await c.fetchval("SELECT quantity FROM rc_inventory WHERE guild_id=$1 AND user_id=$2 AND item=$3", g, u, item) or 0
    return quantity - reserved

async def add_regular(c, g, u, item):
    result = await c.fetchval("""INSERT INTO rc_inventory VALUES($1,$2,$3,1)
        ON CONFLICT(guild_id,user_id,item) DO UPDATE SET quantity=rc_inventory.quantity+1
        WHERE rc_inventory.quantity<1000000 RETURNING quantity""", g, u, item)
    if result is None:
        raise EconomyError("Recipient's inventory is full for that item.")

async def move_item(c, g, owner, recipient, item, serial):
    """Transfer one available asset, or retire it if recipient is None."""
    if await available(c, g, owner, item, serial) < 1:
        raise EconomyError("You do not own an available copy; an active trade may reserve it.")
    if serial:
        await c.execute("UPDATE rc_collectibles SET owner_id=$4 WHERE guild_id=$1 AND item=$2 AND serial=$3", g, item, serial, recipient)
    else:
        await c.execute("UPDATE rc_inventory SET quantity=quantity-1 WHERE guild_id=$1 AND user_id=$2 AND item=$3", g, owner, item)
        if recipient is not None:
            await add_regular(c, g, recipient, item)


class Shop(commands.Cog):
    trade = app_commands.Group(name="trade", description="Trade fictional items for RC", guild_only=True)

    def __init__(self, bot):
        self.bot = bot

    async def run(self, i, action, *, private=False):
        await i.response.defer(ephemeral=private)
        economy = self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await i.followup.send("Economy unavailable.", ephemeral=private,allowed_mentions=discord.AllowedMentions.none())
            return
        db = economy.db
        try:
            async with db.pool.acquire() as conn, conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock($1::bigint)", SHOP_LOCK)
                await conn.execute(SCHEMA)
                result = await action(db, conn, i.guild_id, i.user.id)
        except EconomyError as exc:
            result = str(exc)
        await i.followup.send(embed=branded_embed(section="Marketplace", title="⭐ Rockstar Shop", description=result,
                              color=0xFFD700), ephemeral=private, allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(description="Browse fictional luxury items and limited collectibles")
    async def shop(self, interaction: discord.Interaction):
        regular = "\n".join(f"**{item_label(k)}** — {v:,} RC · {rarity(k)}" for k,v in ITEMS.items())
        if interaction.guild_id is None:
            limited = "\n".join(f"**{item_label(k)}** — {p:,} RC · Edition of {cap}" for k,(p,cap) in COLLECTIBLES.items())
            await interaction.response.send_message(embed=branded_embed(section="Marketplace", title="⭐ Rockstar Shop",
                description=regular+"\n\n**Limited editions**\n"+limited,color=0xFFD700),ephemeral=False,allowed_mentions=discord.AllowedMentions.none())
            return
        async def action(db,c,g,u):
            rows = await c.fetch("SELECT item,count(*) AS issued FROM rc_collectibles WHERE guild_id=$1 GROUP BY item",g)
            issued = {r["item"]:r["issued"] for r in rows}
            limited = "\n".join(f"**{item_label(k)}** — {p:,} RC · {max(0,cap-issued.get(k,0))}/{cap} left"
                                for k,(p,cap) in COLLECTIBLES.items())
            return regular+"\n\n**Limited editions**\n"+limited
        await self.run(interaction,action)

    @app_commands.command(description="Purchase a fictional item or limited collectible")
    @app_commands.guild_only()
    @app_commands.choices(item=CHOICES)
    async def buy(self, interaction: discord.Interaction, item: app_commands.Choice[str]):
        async def action(db,c,g,u):
            k = item.value
            serial = 0
            if k in COLLECTIBLES:
                serial = await c.fetchval("SELECT coalesce(max(serial),0)+1 FROM rc_collectibles WHERE guild_id=$1 AND item=$2",g,k)
                if serial > COLLECTIBLES[k][1]:
                    raise EconomyError("This limited edition is sold out.")
            await db.change(c,g,u,str(interaction.id),"shop:buy",-PRICE[k])
            if serial:
                await c.execute("INSERT INTO rc_collectibles(guild_id,item,serial,owner_id) VALUES($1,$2,$3,$4)",g,k,serial,u)
            else:
                await add_regular(c,g,u,k)
                await record_assets(c,g,u,"collector")
            return f"Purchased **{item_label(k,serial)}** for {PRICE[k]:,} RC."
        await self.run(interaction,action)

    @app_commands.command(description="Sell an item for half its original price; limited serials retire")
    @app_commands.guild_only()
    @app_commands.choices(item=CHOICES)
    @app_commands.describe(serial="Required for limited collectibles; leave blank for regular items")
    async def sell(self,interaction:discord.Interaction,item:app_commands.Choice[str],
                   serial:app_commands.Range[int,0,100]=0):
        async def action(db,c,g,u):
            k=item.value
            await move_item(c,g,u,None,k,serial)
            await db.payout(c,g,u,str(interaction.id),"shop:sell",PRICE[k]//2)
            return f"Sold **{item_label(k,serial)}** for {PRICE[k]//2:,} RC. Wallet overflow is reserved for /claimpayouts."+(" Serial permanently retired." if serial else "")
        await self.run(interaction,action)

    @app_commands.command(description="View your fictional items and collectible serials")
    @app_commands.guild_only()
    async def inventory(self,interaction:discord.Interaction,page:app_commands.Range[int,1,1000]=1):
        async def action(db,c,g,u):
            rows=await c.fetch("SELECT item,quantity FROM rc_inventory WHERE guild_id=$1 AND user_id=$2 AND quantity>0 ORDER BY item",g,u)
            limited=await c.fetch("SELECT item,serial FROM rc_collectibles WHERE guild_id=$1 AND owner_id=$2 ORDER BY item,serial",g,u)
            reserved=await c.fetch("""SELECT item,serial,count(*) AS n FROM rc_item_trades
                WHERE guild_id=$1 AND seller=$2 AND status='pending' AND expires_at>now() GROUP BY item,serial""",g,u)
            held={(r["item"],r["serial"]):r["n"] for r in reserved}
            lines=[f"**{item_label(r['item'])}** × {r['quantity']:,}"+(f" ({held[(r['item'],0)]} reserved)" if held.get((r['item'],0)) else "") for r in rows]
            lines += [f"**{item_label(r['item'],r['serial'])}** · Limited"+(" · Reserved" if held.get((r['item'],r['serial'])) else "") for r in limited]
            if not lines:
                return "Inventory empty."
            pages=(len(lines)+19)//20
            if page>pages:
                raise EconomyError(f"Choose a page from 1 to {pages}.")
            value=sum(r["quantity"]*(ITEMS.get(r["item"],0)//2) for r in rows)+sum(PRICE.get(r["item"],0)//2 for r in limited)
            return "\n".join(lines[(page-1)*20:page*20])+f"\n\nResale value: {value:,} RC · Page {page}/{pages}"
        await self.run(interaction,action)

    @app_commands.command(description="View an item's rarity, purchase and resale price")
    @app_commands.choices(item=CHOICES)
    async def iteminfo(self,interaction:discord.Interaction,item:app_commands.Choice[str]):
        k=item.value
        text=f"**{item_label(k)}** · {rarity(k)}\nPurchase: {PRICE[k]:,} RC\nResale: {PRICE[k]//2:,} RC"
        if k in COLLECTIBLES:
            text+=f"\nOnly {COLLECTIBLES[k][1]} lifetime serials per server. Selling to the shop permanently retires the serial."
        await interaction.response.send_message(text,ephemeral=False,allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(description="Gift one fictional item to another member")
    @app_commands.guild_only()
    @app_commands.choices(item=CHOICES)
    async def gift(self,interaction:discord.Interaction,member:discord.Member,
                   item:app_commands.Choice[str],serial:app_commands.Range[int,0,100]=0):
        async def action(db,c,g,u):
            if member.bot or member.id==u:
                raise EconomyError("Choose another human member.")
            k=item.value
            for user in sorted((u,member.id)):
                await db.account(c,g,user)
            await db.change(c,g,u,str(interaction.id)+":out","gift:send",0)
            await db.change(c,g,member.id,str(interaction.id)+":in","gift:receive",0)
            await move_item(c,g,u,member.id,k,serial)
            if not serial:
                await record_assets(c,g,member.id,"collector")
            return f"Gifted **{item_label(k,serial)}** to {member.display_name}."
        await self.run(interaction,action)

    @app_commands.command(description="View your luxury collection progress")
    @app_commands.guild_only()
    async def collection(self,interaction:discord.Interaction):
        async def action(db,c,g,u):
            regular=await c.fetch("SELECT item FROM rc_inventory WHERE guild_id=$1 AND user_id=$2 AND quantity>0",g,u)
            unique=await c.fetch("SELECT item,count(*) AS n FROM rc_collectibles WHERE guild_id=$1 AND owner_id=$2 GROUP BY item",g,u)
            owned={r["item"] for r in regular}
            limited={r["item"]:r["n"] for r in unique}
            lines=[f"Collected **{len(owned.intersection(ITEMS))}/{len(ITEMS)}** regular item types."]
            lines += [("✓ " if k in owned else "○ ")+item_label(k)+" · "+rarity(k) for k in ITEMS]
            lines += [f"\nLimited types: **{len(set(limited).intersection(COLLECTIBLES))}/{len(COLLECTIBLES)}**"]
            lines += [f"{item_label(k)}: {limited.get(k,0)}/{cap} serials owned" for k,(_,cap) in COLLECTIBLES.items()]
            return "\n".join(lines)
        await self.run(interaction,action)

    @trade.command(name="offer",description="Reserve one item and offer it to a member for credits")
    @app_commands.choices(item=CHOICES)
    async def trade_offer(self,interaction:discord.Interaction,member:discord.Member,
                          item:app_commands.Choice[str],price:app_commands.Range[int,1,1000000000],
                          serial:app_commands.Range[int,0,100]=0):
        async def action(db,c,g,u):
            if member.bot or member.id==u:
                raise EconomyError("Choose another human member.")
            pending=await c.fetchval("""SELECT count(*) FROM rc_item_trades WHERE guild_id=$1
                AND seller=$2 AND status='pending' AND expires_at>now()""",g,u)
            if pending>=5:
                raise EconomyError("You may have at most five active trade offers.")
            if await available(c,g,u,item.value,serial)<1:
                raise EconomyError("You do not own an available copy.")
            await db.change(c,g,u,str(interaction.id)+":offer","trade:offer",0)
            await c.execute("""INSERT INTO rc_item_trades(id,guild_id,seller,buyer,item,serial,price)
                VALUES($1,$2,$3,$4,$5,$6,$7)""",interaction.id,g,u,member.id,item.value,serial,price)
            return f"Offer `{interaction.id}`: **{item_label(item.value,serial)}** to {member.display_name} for **{price:,} RC**.\nExpires in 15 minutes. Tell the buyer to use /trade offers to review and accept."
        await self.run(interaction,action)

    @trade.command(name="offers",description="Review offers you sent or received")
    async def trade_offers(self,interaction:discord.Interaction,page:app_commands.Range[int,1,100000]=1):
        async def action(db,c,g,u):
            rows=await c.fetch("""SELECT * FROM rc_item_trades WHERE guild_id=$1 AND (seller=$2 OR buyer=$2)
                AND status='pending' AND expires_at>now() ORDER BY id DESC LIMIT 11 OFFSET $3""",g,u,(page-1)*10)
            if not rows:
                return "No active offers on this page."
            lines=[]
            for r in rows[:10]:
                direction=f"From <@{r['seller']}>" if r["buyer"]==u else f"To <@{r['buyer']}>"
                lines.append(f"`{r['id']}` · {direction}\n**{item_label(r['item'],r['serial'])}** · {r['price']:,} RC · expires <t:{int(r['expires_at'].timestamp())}:R>")
            return "\n\n".join(lines)+f"\n\nPage {page}"+(" · More offers available" if len(rows)>10 else "")
        await self.run(interaction,action,private=True)

    @trade.command(name="accept",description="Confirm the exact item and price of an incoming offer")
    @app_commands.describe(offer_id="Copy the offer ID from /trade offers",
                           price="Confirm the exact RC price listed in the offer")
    async def trade_accept(self,interaction:discord.Interaction,offer_id:str,
                           price:app_commands.Range[int,1,1000000000]):
        async def action(db,c,g,u):
            try:
                oid=int(offer_id)
                if not 0<oid<2**63:
                    raise ValueError
            except ValueError:
                raise EconomyError("Invalid offer ID.") from None
            r=await c.fetchrow("""SELECT * FROM rc_item_trades WHERE id=$1 AND guild_id=$2 AND buyer=$3
                AND status='pending' AND expires_at>now()""",oid,g,u)
            if r is None:
                raise EconomyError("This incoming offer is unavailable or expired.")
            if price!=r["price"]:
                raise EconomyError("Price does not match the offer. Review /trade offers.")
            seller=r["seller"]
            for user in sorted((u,seller)):
                await db.account(c,g,user)
            # Mark accepted first, removing this reservation; all mutations
            # roll back together if the item, capacity or payment fails.
            await c.execute("UPDATE rc_item_trades SET status='accepted' WHERE id=$1",oid)
            await move_item(c,g,seller,u,r["item"],r["serial"])
            await db.change(c,g,u,f"trade:{oid}:pay","trade:pay",-price)
            await db.payout(c,g,seller,f"trade:{oid}:receive","trade:receive",price)
            if not r["serial"]:
                await record_assets(c,g,u,"collector")
            return f"Trade complete: **{item_label(r['item'],r['serial'])}** for **{price:,} RC**."
        await self.run(interaction,action)

    @trade.command(name="cancel",description="Withdraw your offer or decline an incoming offer")
    async def trade_cancel(self,interaction:discord.Interaction,offer_id:str):
        async def action(db,c,g,u):
            try:
                oid=int(offer_id)
                if not 0<oid<2**63:
                    raise ValueError
            except ValueError:
                raise EconomyError("Invalid offer ID.") from None
            changed=await c.fetchval("""UPDATE rc_item_trades SET status='canceled'
                WHERE id=$1 AND guild_id=$2 AND (seller=$3 OR buyer=$3)
                AND status='pending' AND expires_at>now() RETURNING id""",oid,g,u)
            if changed is None:
                raise EconomyError("No active offer found.")
            return "Offer canceled. The item is no longer reserved."
        await self.run(interaction,action)


async def setup(bot):
    await bot.add_cog(Shop(bot))

