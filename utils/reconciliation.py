"""Read-only ledger reconciliation; never silently alter a player's balances."""
async def account_reconciliation(c,g,user=None):
    return await c.fetch("""WITH totals AS (
        SELECT user_id,coalesce(sum(wallet_delta),0) AS wallet,coalesce(sum(bank_delta),0) AS bank
        FROM rc_ledger WHERE guild_id=$1 AND ($2::bigint IS NULL OR user_id=$2) GROUP BY user_id
      ) SELECT a.user_id,a.wallet,a.bank,coalesce(t.wallet,0) AS logged_wallet,coalesce(t.bank,0) AS logged_bank
        FROM rc_accounts a LEFT JOIN totals t USING(user_id)
        WHERE a.guild_id=$1 AND ($2::bigint IS NULL OR a.user_id=$2)
        AND (a.wallet<>coalesce(t.wallet,0) OR a.bank<>coalesce(t.bank,0))
        ORDER BY a.user_id LIMIT 11""",g,user)

async def payout_discrepancies(c,g,user=None):
    return await c.fetchval("""SELECT count(*) FROM rc_pending_payouts p
        LEFT JOIN rc_ledger l ON l.operation_id=p.operation_id
        LEFT JOIN rc_payout_totals t ON t.operation_id=p.operation_id
        WHERE p.guild_id=$1 AND ($2::bigint IS NULL OR p.user_id=$2)
        AND (l.operation_id IS NULL OR l.guild_id<>p.guild_id OR l.user_id<>p.user_id
            OR (t.amount IS NOT NULL AND p.amount+l.wallet_delta>t.amount))""",g,user)
