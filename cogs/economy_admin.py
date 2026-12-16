import time
import discord
from utils.embeds import branded_embed
from discord import app_commands
from discord.ext import commands
import config
from utils.database import EconomyError
from utils.admin_controls import audit
from utils.game_admin import active_games, cancel_game, GAMES
from utils.reconciliation import account_reconciliation,payout_discrepancies
from utils.progression import record_assets
from cogs.shop import ITEMS, COLLECTIBLES, CHOICES, SCHEMA as SHOP_SCHEMA, SHOP_LOCK, available, move_item, item_label

class EconomyAdmin(commands.Cog):
    admin=app_commands.Group(name="economyadmin",description="Rockstar owner economy controls",guild_only=True)

    def __init__(self,bot):
        self.bot=bot

    async def run(self,i,action,member=None):
        if i.user.id!=config.OWNER_ID:
            await i.response.send_message("Owner only.",ephemeral=True)
            return
        if member is not None and member.bot:
            await i.response.send_message("Choose a human member.",ephemeral=True)
            return
        await i.response.defer(ephemeral=True)
        economy=self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await i.followup.send("Economy unavailable.",ephemeral=True)
            return
        db=economy.db
        try:
            async with db.pool.acquire() as c,c.transaction():
                body=await action(db,c,i.guild_id)
        except EconomyError as exc:
            body=str(exc)
        await i.followup.send(embed=branded_embed(section="Economy", title="⭐ Economy Administration",description=body,color=0xFFD700),
                              ephemeral=True,allowed_mentions=discord.AllowedMentions.none())

    async def adjust(self,i,member,amount,mode,reason):
        async def action(db,c,g):
            u=member.id
            row=await db.account(c,g,u)
            delta=amount-row["wallet"] if mode=="set" else amount if mode=="add" else -amount
            wallet,bank=await db.change(c,g,u,str(i.id),"owner:"+mode,delta)
            await audit(c,str(i.id),g,i.user.id,u,mode,reason,f"Wallet {row['wallet']} -> {wallet}; bank unchanged ({bank})")
            return f"Wallet: {wallet:,} RC | Bank: {bank:,} RC"
        await self.run(i,action,member)

    @app_commands.command(description="Owner only: set a member's wallet balance")
    @app_commands.guild_only()
    async def setbalance(self,interaction:discord.Interaction,member:discord.Member,amount:app_commands.Range[int,0,1000000000],reason:app_commands.Range[str,1,300]):
        await self.adjust(interaction,member,amount,"set",reason)

    @app_commands.command(description="Owner only: add fictional credits")
    @app_commands.guild_only()
    async def addbalance(self,interaction:discord.Interaction,member:discord.Member,amount:app_commands.Range[int,1,1000000000],reason:app_commands.Range[str,1,300]):
        await self.adjust(interaction,member,amount,"add",reason)

    @app_commands.command(description="Owner only: remove fictional credits")
    @app_commands.guild_only()
    async def removebalance(self,interaction:discord.Interaction,member:discord.Member,amount:app_commands.Range[int,1,1000000000],reason:app_commands.Range[str,1,300]):
        await self.adjust(interaction,member,amount,"remove",reason)

    @app_commands.command(description="Owner only: inspect a member's credit account")
    @app_commands.guild_only()
    async def inspectaccount(self,interaction:discord.Interaction,member:discord.Member):
        async def action(db,c,g):
            u=member.id
            row=await c.fetchrow("SELECT wallet,bank FROM rc_accounts WHERE guild_id=$1 AND user_id=$2",g,u)
            if row is None:
                return "No account."
            pending=await c.fetchval("SELECT coalesce(sum(amount),0) FROM rc_pending_payouts WHERE guild_id=$1 AND user_id=$2",g,u)
            frozen=await c.fetchval("SELECT frozen FROM rc_account_controls WHERE guild_id=$1 AND user_id=$2",g,u)
            tx=await c.fetchval("SELECT count(*) FROM rc_ledger WHERE guild_id=$1 AND user_id=$2",g,u)
            return f"Member: <@{u}>\nWallet: {row['wallet']:,} RC | Bank: {row['bank']:,} RC\nReserved payouts: {int(pending):,} RC\nOutgoing transactions: {'Frozen' if frozen else 'Enabled'}\nLedger entries: {tx:,}"
        await self.run(interaction,action,member)

    @admin.command(name="freeze",description="Freeze a member's outgoing credits and item transfers")
    async def freeze(self,interaction:discord.Interaction,member:discord.Member,reason:app_commands.Range[str,1,300]):
        await self.freeze_account(interaction,member,True,reason)

    @admin.command(name="unfreeze",description="Restore a member's outgoing economy transactions")
    async def unfreeze(self,interaction:discord.Interaction,member:discord.Member,reason:app_commands.Range[str,1,300]):
        await self.freeze_account(interaction,member,False,reason)

    async def freeze_account(self,i,member,frozen,reason):
        async def action(db,c,g):
            u=member.id
            # Serializes with every outgoing ledger mutation for the member.
            await db.account(c,g,u)
            await c.execute("""INSERT INTO rc_account_controls VALUES($1,$2,$3)
                ON CONFLICT(guild_id,user_id) DO UPDATE SET frozen=EXCLUDED.frozen""",g,u,frozen)
            await audit(c,str(i.id),g,i.user.id,u,"freeze" if frozen else "unfreeze",reason,f"Outgoing frozen={frozen}")
            return f"Outgoing transactions {'frozen' if frozen else 'restored'} for <@{u}>. Incoming credits, existing refunds and earned payouts remain available."
        await self.run(i,action,member)

    @admin.command(name="maintenance",description="Pause or resume new spending and reward claims in this server")
    async def maintenance(self,interaction:discord.Interaction,enabled:bool,reason:app_commands.Range[str,1,300]):
        async def action(db,c,g):
            await c.execute("""INSERT INTO rc_economy_controls VALUES($1,$2)
                ON CONFLICT(guild_id) DO UPDATE SET maintenance=EXCLUDED.maintenance""",g,enabled)
            await audit(c,str(interaction.id),g,interaction.user.id,0,"maintenance",reason,f"Enabled={enabled}")
            return ("Maintenance enabled: new spending and reward claims paused. Existing in-flight operations may finish; refunds and settlements continue."
                    if enabled else "Maintenance disabled; normal activity resumed.")
        await self.run(interaction,action)

    @admin.command(name="resetbalances",description="Reset wallet to 1,000 RC and bank to zero; retain all assets and history")
    @app_commands.describe(confirm="Enter RESET BALANCES to explicitly confirm the reset")
    async def resetbalances(self,interaction:discord.Interaction,member:discord.Member,reason:app_commands.Range[str,1,300],confirm:str):
        async def action(db,c,g):
            if confirm!="RESET BALANCES":
                raise EconomyError("Enter RESET BALANCES exactly to confirm. No balances changed.")
            u=member.id
            row=await db.account(c,g,u)
            await db.change(c,g,u,str(interaction.id),"owner:resetbalances",1000-row["wallet"],-row["bank"])
            await audit(c,str(interaction.id),g,interaction.user.id,u,"resetbalances",reason,
                        f"Wallet {row['wallet']} -> 1000; bank {row['bank']} -> 0")
            return "Wallet reset to 1,000 RC and bank to 0. Inventory, businesses, stocks, active wagers, pending payouts and history remain intact."
        await self.run(interaction,action,member)

    @admin.command(name="giveitem",description="Grant regular fictional items without minting limited serials")
    @app_commands.choices(item=[app_commands.Choice(name=k.title(),value=k) for k in ITEMS])
    async def giveitem(self,interaction:discord.Interaction,member:discord.Member,item:app_commands.Choice[str],
                       quantity:app_commands.Range[int,1,1000],reason:app_commands.Range[str,1,300]):
        async def action(db,c,g):
            u=member.id
            k=item.value
            if k not in ITEMS:
                raise EconomyError("Only standard items may be granted.")
            await c.execute("SELECT pg_advisory_xact_lock($1::bigint)",SHOP_LOCK)
            await c.execute(SHOP_SCHEMA)
            await db.account(c,g,u)
            new=await c.fetchval("""INSERT INTO rc_inventory VALUES($1,$2,$3,$4)
                ON CONFLICT(guild_id,user_id,item) DO UPDATE SET quantity=rc_inventory.quantity+EXCLUDED.quantity
                WHERE rc_inventory.quantity+EXCLUDED.quantity<=1000000 RETURNING quantity""",g,u,k,quantity)
            if new is None:
                raise EconomyError("Inventory holding limit exceeded.")
            await db.change(c,g,u,str(interaction.id),"owner:giveitem",0)
            await record_assets(c,g,u,"collector")
            await audit(c,str(interaction.id),g,interaction.user.id,u,"giveitem",reason,f"{k} +{quantity}; total={new}")
            return f"Granted {quantity:,} × {item_label(k)} to <@{u}>. New quantity: {new:,}."
        await self.run(interaction,action,member)

    @admin.command(name="removeitem",description="Remove unreserved regular items or retire one owned limited serial")
    @app_commands.choices(item=CHOICES)
    async def removeitem(self,interaction:discord.Interaction,member:discord.Member,item:app_commands.Choice[str],
                         quantity:app_commands.Range[int,1,1000],reason:app_commands.Range[str,1,300],
                         serial:app_commands.Range[int,0,100]=0):
        async def action(db,c,g):
            u=member.id
            k=item.value
            await c.execute("SELECT pg_advisory_xact_lock($1::bigint)",SHOP_LOCK)
            await c.execute(SHOP_SCHEMA)
            await db.account(c,g,u)
            if k in COLLECTIBLES:
                if quantity!=1:
                    raise EconomyError("Retire one limited serial at a time.")
                await move_item(c,g,u,None,k,serial)
            else:
                if await available(c,g,u,k,serial)<quantity:
                    raise EconomyError("Insufficient unreserved copies. Cancel the item trade first if needed.")
                await c.execute("UPDATE rc_inventory SET quantity=quantity-$4 WHERE guild_id=$1 AND user_id=$2 AND item=$3",g,u,k,quantity)
            await db.change(c,g,u,str(interaction.id),"owner:removeitem",0)
            await audit(c,str(interaction.id),g,interaction.user.id,u,"removeitem",reason,f"{k} serial={serial} -{quantity}")
            return f"Removed {quantity:,} × {item_label(k,serial)} from <@{u}>."+(" Serial retired permanently." if serial else "")+" No credits issued."
        await self.run(interaction,action,member)

    @admin.command(name="games",description="List IDs of current game sessions for diagnosis")
    async def games(self,interaction:discord.Interaction):
        async def action(db,c,g):
            rows=await active_games(c,g)
            return "\n".join(rows) or "No active games."
        await self.run(interaction,action)

    @admin.command(name="cancelgame",description="Cancel an unsettled session and return the original reserved stakes")
    @app_commands.choices(game=[app_commands.Choice(name=k.title(),value=k) for k in GAMES])
    async def cancelgame(self,interaction:discord.Interaction,game:app_commands.Choice[str],game_id:str,
                         reason:app_commands.Range[str,1,300],confirm:bool):
        async def action(db,c,g):
            if not confirm:
                raise EconomyError("Cancellation requires confirm=True. Nothing changed.")
            total,count=await cancel_game(db,c,g,game.value,game_id)
            await audit(c,str(interaction.id),g,interaction.user.id,0,"cancelgame",reason,
                        f"{game.value}:{game_id}; refunded {total} RC to {count} participants")
            return f"{game.value.title()} game `{game_id}` canceled. Refunded {total:,} RC to {count} participants. Wallet overflow is reserved. No completed outcome was changed."
        await self.run(interaction,action)

    @admin.command(name="audit",description="View recent owner economy actions and reasons")
    async def auditlog(self,interaction:discord.Interaction,member:discord.Member=None,page:app_commands.Range[int,1,100000]=1):
        async def action(db,c,g):
            rows=await c.fetch("""SELECT user_id,action,reason,detail,created_at FROM rc_owner_audit
                WHERE guild_id=$1 AND ($2::bigint IS NULL OR user_id=$2)
                ORDER BY created_at DESC,operation_id DESC LIMIT 6 OFFSET $3""",g,member.id if member else None,(page-1)*5)
            lines=[]
            for r in rows[:5]:
                name=f"<@{r['user_id']}>" if r["user_id"] else "Server"
                reason=discord.utils.escape_markdown(r["reason"][:300])[:320]
                detail=discord.utils.escape_markdown(r["detail"][:200])[:220]
                lines.append(f"**{r['action']}** · {name} · <t:{int(r['created_at'].timestamp())}:R>\n{detail}\nReason: {reason}")
            return ("\n\n".join(lines) or "No audit entries on this page.")+f"\n\nPage {page}"+(" · More entries available" if len(rows)>5 else "")
        await self.run(interaction,action,member)

    @admin.command(name="economystats",description="View server-wide balances, pending payouts, and account totals")
    async def economystats(self,interaction:discord.Interaction):
        async def action(db,c,g):
            r=await c.fetchrow("""SELECT count(*) AS accounts,coalesce(sum(wallet),0) AS wallet,
                coalesce(sum(bank),0) AS bank FROM rc_accounts WHERE guild_id=$1""",g)
            pending=await c.fetchval("SELECT coalesce(sum(amount),0) FROM rc_pending_payouts WHERE guild_id=$1",g)
            frozen=await c.fetchval("SELECT count(*) FROM rc_account_controls WHERE guild_id=$1 AND frozen",g)
            ledger=await c.fetchval("SELECT count(*) FROM rc_ledger WHERE guild_id=$1",g)
            return f"Accounts: {r['accounts']:,} | Frozen: {frozen:,}\nWallets: {int(r['wallet']):,} RC\nBanks: {int(r['bank']):,} RC\nReserved payouts: {int(pending):,} RC\nLedger entries: {ledger:,}\nCirculating liquid balance: {int(r['wallet']+r['bank']+pending):,} RC (excludes assets and active stakes)"
        await self.run(interaction,action)

    @admin.command(name="reconcile",description="Check balances against ledger records; report only")
    async def reconcile(self,interaction:discord.Interaction,member:discord.Member=None):
        async def action(db,c,g):
            u=member.id if member else None
            rows=await account_reconciliation(c,g,u)
            pending=await payout_discrepancies(c,g,u)
            lines=[f"<@{r['user_id']}>: wallet {r['wallet']:,} vs ledger {int(r['logged_wallet']):,}; bank {r['bank']:,} vs ledger {int(r['logged_bank']):,}" for r in rows[:10]]
            body="\n".join(lines) or "No wallet or bank discrepancies found."
            if len(rows)>10:
                body+="\nAdditional discrepancies not displayed; inspect members individually."
            return body+f"\nPending-payout discrepancies: {pending:,}. No balances changed. Legacy accounts with unexplained opening balances may require manual review."
        await self.run(interaction,action,member)

    @admin.command(name="diagnostics",description="Check database connectivity, economy mode and loaded cogs")
    async def diagnostics(self,interaction:discord.Interaction):
        async def action(db,c,g):
            start=time.monotonic()
            result=await c.fetchval("SELECT 1")
            elapsed=(time.monotonic()-start)*1000
            maintenance=await c.fetchval("SELECT maintenance FROM rc_economy_controls WHERE guild_id=$1",g)
            games=await active_games(c,g)
            return f"Database: {'Connected' if result==1 else 'Unknown'} ({elapsed:.1f} ms query)\nGateway latency: {self.bot.latency*1000:.0f} ms\nLoaded cogs: {len(self.bot.cogs)}\nTop-level commands: {len(self.bot.tree.get_commands())}\nMaintenance: {'On' if maintenance else 'Off'}\nVisible active game entries: {len(games)} (bounded list)"
        await self.run(interaction,action)

    @admin.command(name="errors",description="Show recent command error types from this process")
    async def errors(self,interaction:discord.Interaction):
        async def action(db,c,g):
            errors=[r for r in getattr(self.bot,"recent_command_errors",[]) if r[0]==g]
            return "\n".join(f"<t:{ts}:R> · /{name} · {kind}" for _,ts,name,kind in errors[-10:]) or "No recorded command errors in this server during the current bot process."
        await self.run(interaction,action)

async def setup(bot):
    await bot.add_cog(EconomyAdmin(bot))
