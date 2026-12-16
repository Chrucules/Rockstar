"""Owner-only economy controls shared by the database and admin cog."""
SCHEMA = """
CREATE TABLE IF NOT EXISTS rc_account_controls (
    guild_id BIGINT NOT NULL,user_id BIGINT NOT NULL,frozen BOOLEAN NOT NULL DEFAULT FALSE,
    PRIMARY KEY(guild_id,user_id)
);
CREATE TABLE IF NOT EXISTS rc_economy_controls (
    guild_id BIGINT PRIMARY KEY,maintenance BOOLEAN NOT NULL DEFAULT FALSE
);
CREATE TABLE IF NOT EXISTS rc_owner_audit (
    operation_id TEXT PRIMARY KEY,guild_id BIGINT NOT NULL,owner_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,action TEXT NOT NULL,reason TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE rc_owner_audit ADD COLUMN IF NOT EXISTS detail TEXT NOT NULL DEFAULT '';
CREATE INDEX IF NOT EXISTS rc_owner_audit_guild_idx ON rc_owner_audit(guild_id,created_at DESC);
"""

# Zero-credit gifting and asset sales also move value out of an account.
ASSET_OUTGOING = frozenset({"gift:send","trade:offer","trade:receive",
                            "shop:sell","business:sell","stock:sell","crime"})
NEW_REWARDS = frozenset({"daily","weekly","work","beg","quest"})

def restricted_activity(kind,wallet_delta,bank_delta):
    """Return (block when frozen, block during maintenance).
    Settlements, refunds, pending claims and incoming transfers stay available.
    Only trusted server code supplies the ledger kind.
    """
    if kind.startswith("owner:"):
        return False,False
    outgoing=wallet_delta<0 or bank_delta<0 or kind in ASSET_OUTGOING
    return outgoing,outgoing or kind in NEW_REWARDS

async def audit(c,operation,g,owner,user,action,reason,detail):
    await c.execute("""INSERT INTO rc_owner_audit(operation_id,guild_id,owner_id,user_id,action,reason,detail)
        VALUES($1,$2,$3,$4,$5,$6,$7)""",operation,g,owner,user,action,reason,detail)
