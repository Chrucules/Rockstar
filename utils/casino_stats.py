"""Settled wager outcomes; keep cash flows, refunds and completed results distinct."""

# Legacy and current duel entries share the same ledger kinds as solo
# games. Distinguish them by their durable operation ID, without rewriting
# old ledger rows or the shared wager-limit accounting.
def game_case(alias):
    return f"""CASE
        WHEN {alias}.kind LIKE 'coinflip:%' AND {alias}.operation_id LIKE 'coinflip:%' THEN 'coinflipduel'
        WHEN {alias}.kind LIKE 'rps:%' AND ({alias}.operation_id LIKE 'rps:%'
          OR {alias}.operation_id LIKE 'admincancel:rps:%') THEN 'rpsduel'
        ELSE split_part({alias}.kind,':',1)
        END"""


def display_game(game):
    return {"rps":"RPS","rpsduel":"RPS Duel","coinflipduel":"Coinflip Duel"}.get(game,game.title())


# Canceled stakes never match a result ID.
LEDGER_OUTCOMES = f"""
SELECT {game_case('s')} AS game,(-s.wallet_delta-s.bank_delta) AS stake,
       coalesce(t.amount,r.wallet_delta+coalesce(p.amount,0)) AS returned,
       r.created_at AS ended_at
FROM rc_ledger s JOIN rc_ledger r ON r.guild_id=s.guild_id AND r.user_id=s.user_id
  AND r.kind=replace(s.kind,':stake',':result')
  AND r.operation_id=replace(s.operation_id,':stake',':result')
LEFT JOIN rc_payout_totals t ON t.operation_id=r.operation_id
LEFT JOIN rc_pending_payouts p ON p.operation_id=r.operation_id
WHERE s.guild_id=$1 AND s.user_id=$2 AND (s.wallet_delta<0 OR s.bank_delta<0) AND s.kind IN
    ('coinflip:stake','dice:stake','slots:stake','rps:stake','blackjack:stake','mines:stake')
"""

POKER_OUTCOMES = """
SELECT 'poker' AS game,p.buyin AS stake,p.returned,l.created_at AS ended_at
FROM rc_poker_results p LEFT JOIN rc_ledger l ON
    l.operation_id='poker:'||p.table_id::text||':settle:'||p.user_id::text
    AND l.guild_id=p.guild_id AND l.user_id=p.user_id
WHERE p.guild_id=$1 AND p.user_id=$2
"""

JACKPOT_OUTCOMES = """
SELECT 'jackpot' AS game,e.amount AS stake,
    CASE WHEN r.winner=e.user_id THEN r.pot ELSE 0 END AS returned,
    coalesce(l.created_at,r.expires) AS ended_at
FROM rc_jackpot_rounds r JOIN rc_jackpot_entries e ON e.round_id=r.id
LEFT JOIN rc_ledger l ON l.operation_id='jackpot:'||r.id::text||':winner'
    AND l.guild_id=r.guild_id AND l.user_id=r.winner
WHERE r.guild_id=$1 AND e.user_id=$2 AND r.settled AND r.winner IS NOT NULL
"""

async def outcome_sql(c):
    parts=[LEDGER_OUTCOMES]
    if await c.fetchval("SELECT to_regclass('rc_poker_results') IS NOT NULL"):
        parts.append(POKER_OUTCOMES)
    if await c.fetchval("SELECT to_regclass('rc_jackpot_rounds') IS NOT NULL"):
        parts.append(JACKPOT_OUTCOMES)
    return " UNION ALL ".join(parts)

async def settled_stats(c,g,u):
    query=await outcome_sql(c)
    return await c.fetch(f"""WITH outcomes AS ({query}) SELECT game,
        count(*) AS played,count(*) FILTER(WHERE returned>stake) AS wins,
        count(*) FILTER(WHERE returned<stake) AS losses,count(*) FILTER(WHERE returned=stake) AS even,
        sum(stake) AS stakes,sum(returned) AS returns,sum(returned-stake) AS net,
        max(greatest(returned-stake,0)) AS biggest_win,
        max(greatest(stake-returned,0)) AS biggest_loss
        FROM outcomes GROUP BY game ORDER BY game""",g,u)

async def recent_outcomes(c,g,u,limit=10):
    query=await outcome_sql(c)
    return await c.fetch(f"""WITH outcomes AS ({query})
        SELECT game,stake,returned,ended_at FROM outcomes ORDER BY ended_at DESC NULLS LAST,game LIMIT $3""",g,u,limit)

async def credit_flows(c,g,u):
    return await c.fetch(f"""SELECT {game_case('l')} AS game,
        sum(greatest(-l.wallet_delta-l.bank_delta,0)) AS stakes,
        sum(greatest(coalesce(t.amount,l.wallet_delta+coalesce(p.amount,0)),0)) AS returns,
        sum(CASE WHEN l.kind LIKE '%:refund' OR l.operation_id LIKE 'rps:%:refund:%'
            THEN greatest(coalesce(t.amount,l.wallet_delta+coalesce(p.amount,0)),0) ELSE 0 END) AS refunds
        FROM rc_ledger l LEFT JOIN rc_payout_totals t USING(operation_id)
        LEFT JOIN rc_pending_payouts p USING(operation_id)
        WHERE l.guild_id=$1 AND l.user_id=$2 AND split_part(l.kind,':',1) IN
        ('coinflip','dice','slots','rps','blackjack','mines','poker','jackpot')
        GROUP BY game ORDER BY game""",g,u)

def summary(rows):
    keys=("played","wins","losses","even","stakes","returns","net")
    totals={key:sum(int(r[key]) for r in rows) for key in keys}
    totals["biggest_win"]=max((int(r["biggest_win"]) for r in rows),default=0)
    totals["biggest_loss"]=max((int(r["biggest_loss"]) for r in rows),default=0)
    totals["favorite"]=min(rows,key=lambda r:(-r["played"],r["game"]))["game"] if rows else "None"
    return totals
