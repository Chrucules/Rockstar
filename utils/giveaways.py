"""Database-backed, free-entry giveaways. No economy or credit mutations."""
import re
import secrets

SCHEMA = """
CREATE TABLE IF NOT EXISTS rockstar_giveaways (
    message_id BIGINT PRIMARY KEY, guild_id BIGINT NOT NULL,
    channel_id BIGINT NOT NULL, host_id BIGINT NOT NULL,
    prize TEXT NOT NULL CHECK(char_length(prize) BETWEEN 1 AND 150),
    winner_count INTEGER NOT NULL CHECK(winner_count BETWEEN 1 AND 20),
    ends_at TIMESTAMPTZ NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','ended','canceled')),
    winners BIGINT[] NOT NULL DEFAULT '{}',
    all_winners BIGINT[] NOT NULL DEFAULT '{}',
    draw_number INTEGER NOT NULL DEFAULT 0,
    announced_draw INTEGER NOT NULL DEFAULT 0,
    revision BIGINT NOT NULL DEFAULT 0,
    synced_revision BIGINT NOT NULL DEFAULT -1
);
CREATE TABLE IF NOT EXISTS rockstar_giveaway_entries (
    message_id BIGINT REFERENCES rockstar_giveaways(message_id) ON DELETE CASCADE,
    user_id BIGINT NOT NULL,
    PRIMARY KEY(message_id,user_id)
);
CREATE INDEX IF NOT EXISTS rockstar_giveaways_due_idx
    ON rockstar_giveaways(ends_at) WHERE status='active';
"""

class GiveawayError(Exception):
    pass

def duration_seconds(value):
    match = re.fullmatch(r"\s*(\d{1,5})\s*([mhdw])\s*", value.lower())
    if not match:
        raise GiveawayError("Use a duration like 30m, 2h, 1d or 1w.")
    seconds = int(match[1]) * {"m":60,"h":3600,"d":86400,"w":604800}[match[2]]
    if not 60 <= seconds <= 30*86400:
        raise GiveawayError("Duration must be between 1 minute and 30 days.")
    return seconds

def message_id(value):
    if not re.fullmatch(r"[0-9]{1,19}", value) or not 0 < int(value) < 2**63:
        raise GiveawayError("Enter the giveaway message ID shown in the giveaway.")
    return int(value)

class GiveawayStore:
    def __init__(self, pool):
        self.pool = pool

    async def initialize(self):
        async with self.pool.acquire() as c,c.transaction():
            await c.execute("SELECT pg_advisory_xact_lock(748291044)")
            await c.execute(SCHEMA)

    async def create(self, mid, guild, channel, host, prize, winners, seconds):
        async with self.pool.acquire() as c:
            await c.execute("""INSERT INTO rockstar_giveaways
                (message_id,guild_id,channel_id,host_id,prize,winner_count,ends_at)
                VALUES($1,$2,$3,$4,$5,$6,clock_timestamp()+$7*interval '1 second')""",
                mid,guild,channel,host,prize,winners,float(seconds))

    async def snapshot(self, mid):
        async with self.pool.acquire() as c:
            return await c.fetchrow("""SELECT g.*, (SELECT count(*) FROM rockstar_giveaway_entries e
                WHERE e.message_id=g.message_id) AS entries
                FROM rockstar_giveaways g WHERE message_id=$1""",mid)

    async def lock(self,c,mid,guild):
        row=await c.fetchrow("""SELECT *,ends_at<=clock_timestamp() AS expired
            FROM rockstar_giveaways WHERE message_id=$1 AND guild_id=$2 FOR UPDATE""",mid,guild)
        if row is None:
            raise GiveawayError("Giveaway not found in this server.")
        return row

    async def entry(self,mid,guild,channel,user,join):
        async with self.pool.acquire() as c,c.transaction():
            row=await self.lock(c,mid,guild)
            if row["channel_id"]!=channel:
                raise GiveawayError("This is not the original giveaway message.")
            if row["status"]!="active" or row["expired"]:
                raise GiveawayError("This giveaway has ended or been canceled.")
            if user==row["host_id"] and join:
                raise GiveawayError("The host cannot enter their own giveaway.")
            if join:
                changed=await c.fetchval("""INSERT INTO rockstar_giveaway_entries VALUES($1,$2)
                    ON CONFLICT DO NOTHING RETURNING user_id""",mid,user)
                response="You're entered! 🎉" if changed is not None else "You're already entered."
            else:
                changed=await c.fetchval("""DELETE FROM rockstar_giveaway_entries
                    WHERE message_id=$1 AND user_id=$2 RETURNING user_id""",mid,user)
                response="You left the giveaway." if changed is not None else "You haven't entered this giveaway."
            if changed is not None:
                await c.execute("UPDATE rockstar_giveaways SET revision=revision+1 WHERE message_id=$1",mid)
            return response

    async def finish(self,mid,guild,operation):
        async with self.pool.acquire() as c,c.transaction():
            row=await self.lock(c,mid,guild)
            if operation=="expire" and (row["status"]!="active" or not row["expired"]):
                return False
            if operation in ("end","expire","cancel"):
                if row["status"]!="active":
                    raise GiveawayError("This giveaway is no longer active.")
                if operation=="cancel":
                    await c.execute("""UPDATE rockstar_giveaways SET status='canceled',
                        revision=revision+1 WHERE message_id=$1""",mid)
                    return True
            elif operation=="reroll":
                if row["status"]!="ended":
                    raise GiveawayError("Only a completed giveaway can be rerolled.")
                if row["announced_draw"]<row["draw_number"] and row["winners"]:
                    raise GiveawayError("Wait until the previous winners are announced before rerolling.")
            else:
                raise ValueError("Unknown giveaway action.")
            excluded=set(row["all_winners"])
            entries=await c.fetch("SELECT user_id FROM rockstar_giveaway_entries WHERE message_id=$1 ORDER BY user_id",mid)
            eligible=[r["user_id"] for r in entries if r["user_id"] not in excluded]
            if operation=="reroll" and not eligible:
                raise GiveawayError("No unused participants are available for a reroll.")
            selected=secrets.SystemRandom().sample(eligible,min(len(eligible),row["winner_count"]))
            await c.execute("""UPDATE rockstar_giveaways SET status='ended',winners=$2,
                all_winners=all_winners || $2::bigint[],draw_number=draw_number+1,
                revision=revision+1 WHERE message_id=$1""",mid,selected)
            return True

    async def due(self):
        async with self.pool.acquire() as c:
            return await c.fetch("""SELECT message_id,guild_id FROM rockstar_giveaways
                WHERE status='active' AND ends_at<=clock_timestamp()
                ORDER BY ends_at LIMIT 50""")

    async def dirty(self):
        async with self.pool.acquire() as c:
            return await c.fetch("""SELECT message_id FROM rockstar_giveaways
                WHERE synced_revision<revision OR announced_draw<draw_number
                ORDER BY message_id LIMIT 50""")

    async def mark_synced(self,mid,revision):
        async with self.pool.acquire() as c:
            await c.execute("""UPDATE rockstar_giveaways
                SET synced_revision=greatest(synced_revision,$2) WHERE message_id=$1""",mid,revision)

    async def mark_announced(self,mid,draw):
        async with self.pool.acquire() as c:
            await c.execute("""UPDATE rockstar_giveaways
                SET announced_draw=greatest(announced_draw,$2) WHERE message_id=$1""",mid,draw)
