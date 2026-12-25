import secrets
from datetime import timedelta, datetime, timezone
import discord
from utils.embeds import branded_embed
from discord import app_commands
from discord.ext import commands
from utils.database import EconomyError
from utils.progression import BADGES, daily_quests, week_start, quest_operation, claim_streak, refresh

class RewardsExtra(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def run(self, interaction, action, *, private=False):
        await interaction.response.defer(ephemeral=private)
        economy = self.bot.get_cog("Economy")
        if economy is None or economy.db.pool is None:
            await interaction.followup.send("Economy unavailable.", ephemeral=private,allowed_mentions=discord.AllowedMentions.none())
            return
        try:
            result = await action(economy.db)
        except EconomyError as exc:
            result = str(exc)
        await interaction.followup.send(embed=branded_embed(section="Economy", title="⭐ Rockstar Economy", description=result, color=0xFFD700), ephemeral=private,allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(description="Attempt a fictional risky mission")
    @app_commands.guild_only()
    async def crime(self, interaction: discord.Interaction):
        async def action(db):
            g,u = interaction.guild_id,interaction.user.id
            async with db.pool.acquire() as conn, conn.transaction():
                row = await db.account(conn,g,u)
                ready = await conn.fetchval("""INSERT INTO rc_cooldowns(guild_id,user_id,reward,available_at)
                    VALUES($1,$2,'crime',now()+interval '2 hours')
                    ON CONFLICT(guild_id,user_id,reward) DO UPDATE SET available_at=EXCLUDED.available_at
                    WHERE rc_cooldowns.available_at<=now() RETURNING available_at""",g,u)
                if ready is None:
                    raise EconomyError("Mission is on cooldown.")
                success = secrets.randbelow(100)<55
                if success:
                    earned=1000+secrets.randbelow(2001)
                    reserved=await db.payout(conn,g,u,str(interaction.id),"crime",earned)
                    return f"Mission successful: +{earned:,} RC." + (
                        f" {reserved:,} RC reserved for /claimpayouts." if reserved else "")
                delta=-min(row["wallet"],500+secrets.randbelow(501))
                await db.change(conn,g,u,str(interaction.id),"crime",delta)
                return f"Mission failed: {delta:+,} RC."
        await self.run(interaction,action)

    @app_commands.command(description="View and claim daily and weekly quest rewards")
    @app_commands.guild_only()
    @app_commands.describe(claim="Claim completed rewards automatically (default), or only view progress")
    async def quests(self, interaction: discord.Interaction, claim: bool=True):
        async def action(db):
            g,u=interaction.guild_id,interaction.user.id
            async with db.pool.acquire() as conn, conn.transaction():
                # Account lock serializes simultaneous claim requests.
                await db.account(conn,g,u)
                day=await conn.fetchval("SELECT (now() AT TIME ZONE 'UTC')::date")
                monday=week_start(day)
                start=datetime.combine(day,datetime.min.time(),timezone.utc)
                weekly_start=datetime.combine(monday,datetime.min.time(),timezone.utc)
                rows=await conn.fetch("""SELECT kind,count(*) AS n FROM rc_ledger
                    WHERE guild_id=$1 AND user_id=$2 AND created_at>=$3 AND created_at<$4
                    AND kind IN ('work','daily','beg') GROUP BY kind""",g,u,start,start+timedelta(days=1))
                counts={r["kind"]:r["n"] for r in rows}
                weekly=await conn.fetchval("""SELECT count(DISTINCT (created_at AT TIME ZONE 'UTC')::date)
                    FROM rc_ledger WHERE guild_id=$1 AND user_id=$2 AND kind='work'
                    AND created_at>=$3 AND created_at<$4""",g,u,weekly_start,weekly_start+timedelta(days=7))
                quests=[(key,description,requirements,reward,day,counts)
                        for key,description,requirements,reward in daily_quests(day)]
                quests.append(("weekly_work","Work on five separate UTC days",{"work_days":5},7500,monday,{"work_days":weekly}))
                lines=[]
                total=0
                for key,description,requirements,reward,period,progress in quests:
                    op=quest_operation(key,g,u,period)
                    already=await conn.fetchval("SELECT 1 FROM rc_ledger WHERE operation_id=$1",op)
                    complete=all(progress.get(kind,0)>=target for kind,target in requirements.items())
                    detail=" + ".join(f"{kind.replace('_',' ')} {min(progress.get(kind,0),target)}/{target}" for kind,target in requirements.items())
                    if already:
                        status="✓ Claimed"
                    elif complete and claim:
                        # Payout reserves wallet overflow and shares the unique operation ID.
                        await db.payout(conn,g,u,op,"quest",reward)
                        total+=reward
                        status="✓ Claimed now"
                    elif complete:
                        status="Ready to claim"
                    else:
                        status="In progress"
                    if key=="weekly_work":
                        lines.append("\n**Weekly quest**")
                    lines.append(f"**{description}** — {reward:,} RC\n{detail} · {status}")
                next_day=int((start+timedelta(days=1)).timestamp())
                next_week=int((weekly_start+timedelta(days=7)).timestamp())
                lines.append(f"\nDaily reset: <t:{next_day}:R> · Weekly reset: <t:{next_week}:R>")
                if total:
                    lines.append(f"**Earned {total:,} RC.** Wallet overflow is preserved for /claimpayouts.")
                return "\n".join(lines)
        await self.run(interaction,action)

    @app_commands.command(description="View your private Rockstar economy profile and achievements")
    @app_commands.guild_only()
    async def profile(self, interaction: discord.Interaction):
        async def action(db):
            g,u=interaction.guild_id,interaction.user.id
            # Create the account in a separate transaction. Do not acquire
            # asset locks while holding an account row lock.
            await db.balance(g,u)
            async with db.pool.acquire() as conn,conn.transaction():
                row=await conn.fetchrow("SELECT wallet,bank FROM rc_accounts WHERE guild_id=$1 AND user_id=$2",g,u)
                pending=await conn.fetchval("SELECT coalesce(sum(amount),0) FROM rc_pending_payouts WHERE guild_id=$1 AND user_id=$2",g,u)
                values,badges=await refresh(conn,g,u)
                title=await conn.fetchval("SELECT badge FROM rc_profile_titles WHERE guild_id=$1 AND user_id=$2",g,u)
                stats=await conn.fetchrow("""SELECT count(*) AS transactions,
                    count(*) FILTER (WHERE kind='daily') AS daily,
                    count(*) FILTER (WHERE kind='weekly') AS weekly,
                    count(*) FILTER (WHERE kind='work') AS work,
                    count(*) FILTER (WHERE kind='shop:buy') AS purchases,
                    count(*) FILTER (WHERE kind='quest') AS quests
                    FROM rc_ledger WHERE guild_id=$1 AND user_id=$2""",g,u)
                shares=0
                limited=0
                if await conn.fetchval("SELECT to_regclass('rc_shares') IS NOT NULL"):
                    shares=await conn.fetchval("SELECT coalesce(sum(quantity),0) FROM rc_shares WHERE guild_id=$1 AND user_id=$2",g,u)
                if await conn.fetchval("SELECT to_regclass('rc_collectibles') IS NOT NULL"):
                    limited=await conn.fetchval("SELECT count(*) FROM rc_collectibles WHERE guild_id=$1 AND owner_id=$2",g,u)
                today=await conn.fetchval("SELECT (now() AT TIME ZONE 'UTC')::date")
                dates=await conn.fetch("""SELECT DISTINCT (created_at AT TIME ZONE 'UTC')::date AS day
                    FROM rc_ledger WHERE guild_id=$1 AND user_id=$2 AND kind='daily' ORDER BY day DESC""",g,u)
                streak=claim_streak([d["day"] for d in dates],today)
            name=discord.utils.escape_markdown(interaction.user.display_name)
            lines=[f"**{name}**"+(f" · {title.title()}" if title in badges else ""),
                f"Wallet: {row['wallet']:,} RC | Bank: {row['bank']:,} RC",
                f"Pending payouts: {int(pending):,} RC",
                "Use /networth for the full asset valuation.",
                f"\n**Assets**\nBusinesses: {values['tycoon']} | Shares: {int(shares):,}",
                f"Collection: {values['collector']}/8 original types | Limited serials: {limited}",
                f"\n**Activity**\nTransactions: {stats['transactions']:,} | Work sessions: {stats['work']:,}",
                f"Daily claims: {stats['daily']:,} | Weekly claims: {stats['weekly']:,}",
                f"Consecutive UTC daily-claim dates: {streak:,} | Quest rewards: {stats['quests']:,}",
                f"Shop purchases: {stats['purchases']:,}",
                f"\n**Achievements ({len(badges)}/{len(BADGES)})**",
                ", ".join(key.title() for key in BADGES if key in badges) or "None unlocked yet."]
            return "\n".join(lines)
        await self.run(interaction,action,private=True)

async def setup(bot):
    await bot.add_cog(RewardsExtra(bot))
