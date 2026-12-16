"""Cancel only unsettled, guild-scoped persistent games under their own locks."""
from utils.database import EconomyError

GAMES={
    "blackjack":("rc_blackjack",748291038),
    "mines":("rc_mines",748291035),
    "rps":("rc_rps_duels",748291037),
    "coinflip":("rc_coinflip_duels",748291041),
    "poker":("rc_poker_tables",748291039),
    "jackpot":("rc_jackpot_rounds",748291040),
}

def parse_game_id(value):
    if not value.isascii() or not value.isdecimal() or len(value)>19 or not 0<int(value)<2**63:
        raise EconomyError("Invalid game ID.")
    return int(value)

async def cancel_game(db,c,g,game,game_id):
    """Refund exact reserved principal, not winnings. No mutation of settled games."""
    if game not in GAMES:
        raise EconomyError("Unknown game.")
    oid=parse_game_id(game_id)
    table,lock=GAMES[game]
    await c.execute("SELECT pg_advisory_xact_lock($1::bigint)",lock)
    if not await c.fetchval("SELECT to_regclass($1) IS NOT NULL",table):
        raise EconomyError("No active game found.")
    # Table names come only from the fixed catalog above.
    if game in ("blackjack","mines"):
        row=await c.fetchrow(f"SELECT user_id,wager FROM {table} WHERE guild_id=$1 AND game_id=$2 FOR UPDATE",g,str(oid))
        if not row:
            raise EconomyError("No active game found.")
        refunds=[(row["user_id"],row["wager"])]
    elif game=="rps":
        row=await c.fetchrow("SELECT * FROM rc_rps_duels WHERE guild_id=$1 AND id=$2 AND NOT settled FOR UPDATE",g,oid)
        if not row:
            raise EconomyError("No active game found.")
        refunds=[(uid,row["wager"]) for uid in (row["challenger"],row["opponent"])] if row["accepted"] and row["wager"] else []
    elif game=="coinflip":
        row=await c.fetchrow("SELECT id FROM rc_coinflip_duels WHERE guild_id=$1 AND id=$2 AND status='pending' FOR UPDATE",g,oid)
        if not row:
            raise EconomyError("No pending challenge found.")
        refunds=[]
    elif game=="jackpot":
        row=await c.fetchrow("SELECT id FROM rc_jackpot_rounds WHERE guild_id=$1 AND id=$2 AND NOT settled FOR UPDATE",g,oid)
        if not row:
            raise EconomyError("No active round found.")
        entries=await c.fetch("SELECT user_id,amount FROM rc_jackpot_entries WHERE round_id=$1",oid)
        refunds=[(r["user_id"],r["amount"]) for r in entries]
    else:
        row=await c.fetchrow("SELECT * FROM rc_poker_tables WHERE guild_id=$1 AND id=$2 AND status IN ('waiting','active') FOR UPDATE",g,oid)
        if not row:
            raise EconomyError("No active poker table found.")
        seats=await c.fetch("SELECT user_id,stack FROM rc_poker_seats WHERE table_id=$1 AND guild_id=$2",oid,g)
        # rc_poker_seats.stack remains the original buy-in; in-hand stacks
        # and contributions are tracked separately in JSON. Validate this.
        if any(r["stack"]!=row["buyin"] for r in seats):
            raise EconomyError("Poker seat principal does not match buy-in; cancellation refused.")
        refunds=[(r["user_id"],r["stack"]) for r in seats]
    for uid,amount in sorted(refunds):
        if amount:
            await db.payout(c,g,uid,f"admincancel:{game}:{oid}:{uid}",game+":refund",amount)
    total=sum(amount for _,amount in refunds)
    if game in ("blackjack","mines"):
        await c.execute(f"DELETE FROM {table} WHERE guild_id=$1 AND game_id=$2",g,str(oid))
    elif game=="coinflip":
        await c.execute("UPDATE rc_coinflip_duels SET status='canceled' WHERE guild_id=$1 AND id=$2",g,oid)
    elif game=="jackpot":
        await c.execute("UPDATE rc_jackpot_rounds SET settled=TRUE,winner=NULL,pot=$3 WHERE guild_id=$1 AND id=$2",g,oid,total)
    else:
        await c.execute(f"DELETE FROM {table} WHERE guild_id=$1 AND id=$2",g,oid)
    return total,len(refunds)

async def active_games(c,g):
    result=[]
    # Bounded list per game, including pending multiplayer challenges.
    queries={
        "blackjack":"SELECT game_id AS id,user_id::text AS detail FROM rc_blackjack WHERE guild_id=$1 ORDER BY game_id LIMIT 11",
        "mines":"SELECT game_id AS id,user_id::text AS detail FROM rc_mines WHERE guild_id=$1 ORDER BY game_id LIMIT 11",
        "rps":"SELECT id::text,challenger::text AS detail FROM rc_rps_duels WHERE guild_id=$1 AND NOT settled ORDER BY id LIMIT 11",
        "coinflip":"SELECT id::text,challenger::text AS detail FROM rc_coinflip_duels WHERE guild_id=$1 AND status='pending' ORDER BY id LIMIT 11",
        "poker":"SELECT id::text,host::text AS detail FROM rc_poker_tables WHERE guild_id=$1 AND status IN ('waiting','active') ORDER BY id LIMIT 11",
        "jackpot":"SELECT id::text,'round' AS detail FROM rc_jackpot_rounds WHERE guild_id=$1 AND NOT settled ORDER BY id LIMIT 11",
    }
    for game,(table,_) in GAMES.items():
        if await c.fetchval("SELECT to_regclass($1) IS NOT NULL",table):
            rows=await c.fetch(queries[game],g)
            result.extend(f"{game}: `{r['id']}` ({r['detail']})" for r in rows[:10])
            if len(rows)>10:
                result.append(f"{game}: additional active games not shown")
    return result
