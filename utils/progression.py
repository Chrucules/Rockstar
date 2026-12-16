"""Permanent, guild-scoped badges and UTC quest definitions (no XP system)."""
from datetime import timedelta

# key: (description, target)
BADGES = {
    "millionaire": ("Hold 1 million RC in wallet and bank", 1_000_000),
    "billionaire": ("Hold 1 billion RC in wallet and bank", 1_000_000_000),
    "merchant": ("Complete 10 shop purchases", 10),
    "rockstar": ("Complete 100 work sessions", 100),
    "entrepreneur": ("Purchase a business", 1),
    "tycoon": ("Own five different businesses at once", 5),
    "investor": ("Complete 10 stock purchases", 10),
    "collector": ("Own all eight original shop item types at once", 8),
    "genius": ("Claim 25 quest rewards", 25),
}
LEDGER_BADGES = {
    "shop:buy": "merchant", "work": "rockstar", "business:buy": "entrepreneur",
    "stock:buy": "investor", "quest": "genius",
}
ORIGINAL_ITEMS = ("ring","watch","motorcycle","supercar","mansion","yacht","jet","crown")

SCHEMA = """
CREATE TABLE IF NOT EXISTS rc_achievements (
    guild_id BIGINT NOT NULL,user_id BIGINT NOT NULL,badge TEXT NOT NULL,
    unlocked_at TIMESTAMPTZ NOT NULL DEFAULT now(), PRIMARY KEY(guild_id,user_id,badge)
);
CREATE TABLE IF NOT EXISTS rc_profile_titles (
    guild_id BIGINT NOT NULL,user_id BIGINT NOT NULL,badge TEXT NOT NULL,
    PRIMARY KEY(guild_id,user_id),
    FOREIGN KEY(guild_id,user_id,badge) REFERENCES rc_achievements(guild_id,user_id,badge)
);
CREATE INDEX IF NOT EXISTS rc_ledger_progress_idx ON rc_ledger(guild_id,user_id,kind,created_at);
"""

async def unlock(c,g,u,badge):
    await c.execute("""INSERT INTO rc_achievements(guild_id,user_id,badge)
        VALUES($1,$2,$3) ON CONFLICT DO NOTHING""",g,u,badge)

async def record_ledger_badges(c,g,u,kind,total):
    """Called by Database.change in the same transaction as the ledger write."""
    for badge in ("millionaire","billionaire"):
        if total>=BADGES[badge][1]:
            await unlock(c,g,u,badge)
    badge=LEDGER_BADGES.get(kind)
    if badge and not await c.fetchval("SELECT 1 FROM rc_achievements WHERE guild_id=$1 AND user_id=$2 AND badge=$3",g,u,badge):
        reached=await c.fetchval("""SELECT 1 FROM rc_ledger WHERE guild_id=$1 AND user_id=$2
            AND kind=$3 OFFSET $4 LIMIT 1""",g,u,kind,BADGES[badge][1]-1)
        if reached:
            await unlock(c,g,u,badge)

async def record_assets(c,g,u,badge):
    """Called only after an inventory/business mutation, under its own lock."""
    if badge=="collector":
        count=await c.fetchval("""SELECT count(*) FROM rc_inventory WHERE guild_id=$1
            AND user_id=$2 AND item=ANY($3::text[]) AND quantity>0""",g,u,list(ORIGINAL_ITEMS))
    elif badge=="tycoon":
        count=await c.fetchval("SELECT count(*) FROM rc_businesses WHERE guild_id=$1 AND user_id=$2",g,u)
    else:
        raise ValueError("Unknown asset achievement")
    if count>=BADGES[badge][1]:
        await unlock(c,g,u,badge)

async def progress(c,g,u):
    """Read current progress; missing lazy-created asset tables count as empty."""
    total=await c.fetchval("SELECT wallet+bank FROM rc_accounts WHERE guild_id=$1 AND user_id=$2",g,u) or 0
    counts=await c.fetch("""SELECT kind,count(*) AS n FROM rc_ledger WHERE guild_id=$1 AND user_id=$2
        AND kind=ANY($3::text[]) GROUP BY kind""",g,u,list(LEDGER_BADGES))
    result={k:0 for k in BADGES}
    result.update(millionaire=total,billionaire=total)
    for row in counts:
        result[LEDGER_BADGES[row["kind"]]]=row["n"]
    if await c.fetchval("SELECT to_regclass('rc_inventory') IS NOT NULL"):
        result["collector"]=await c.fetchval("""SELECT count(*) FROM rc_inventory
            WHERE guild_id=$1 AND user_id=$2 AND item=ANY($3::text[]) AND quantity>0""",g,u,list(ORIGINAL_ITEMS))
    if await c.fetchval("SELECT to_regclass('rc_businesses') IS NOT NULL"):
        result["tycoon"]=await c.fetchval("SELECT count(*) FROM rc_businesses WHERE guild_id=$1 AND user_id=$2",g,u)
    return result

async def refresh(c,g,u):
    """Backfill badges from existing records, keeping already-earned badges."""
    values=await progress(c,g,u)
    for key,(_,target) in BADGES.items():
        if values[key]>=target:
            await unlock(c,g,u,key)
    rows=await c.fetch("SELECT badge,unlocked_at FROM rc_achievements WHERE guild_id=$1 AND user_id=$2 ORDER BY unlocked_at,badge",g,u)
    return values,{r["badge"]:r["unlocked_at"] for r in rows if r["badge"] in BADGES}

def week_start(day):
    return day-timedelta(days=day.weekday())

def daily_quests(day):
    """Stable rotation keyed by UTC date, including the original work quest."""
    rotating=(
        ("bonus_beg","Use /beg twice",{"beg":2},750),
        ("bonus_daily","Claim /daily and complete one /work",{"daily":1,"work":1},1000),
        ("bonus_work","Complete four /work sessions",{"work":4},1500),
    )[day.toordinal()%3]
    return (
        ("work","Complete three /work sessions",{"work":3},2500),
        ("daily","Claim /daily",{"daily":1},500),
        rotating,
    )

def quest_operation(key,g,u,period):
    return f"quest:{key}:{g}:{u}:{period}"

def claim_streak(days,today):
    """Consecutive UTC dates through today or yesterday (not elapsed hours)."""
    known=set(days)
    cursor=today if today in known else today-timedelta(days=1)
    streak=0
    while cursor in known:
        streak+=1
        cursor-=timedelta(days=1)
    return streak
