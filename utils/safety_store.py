"""Durable storage for the existing owner-only safety restoration feature."""
import json
from pathlib import Path
from uuid import uuid4

import aiosqlite


class SafetyStore:
    def __init__(self, pool):
        self.pool = pool

    async def initialize(self, legacy_path):
        async with self.pool.acquire() as c, c.transaction():
            await c.execute("""
                CREATE TABLE IF NOT EXISTS rc_safety_backups (
                    guild_id BIGINT PRIMARY KEY,
                    generation TEXT NOT NULL,
                    members JSONB NOT NULL,
                    channels JSONB NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                CREATE TABLE IF NOT EXISTS rc_safety_legacy_imports (
                    guild_id BIGINT PRIMARY KEY
                );
            """)
        path = Path(legacy_path)
        if not path.is_file():
            return
        # Read only: never create, mutate or delete the original backup.
        async with aiosqlite.connect(path.resolve().as_uri()+"?mode=ro", uri=True) as legacy:
            await legacy.execute("BEGIN")
            async with legacy.execute("SELECT name FROM sqlite_master WHERE type='table'") as cur:
                tables = {r[0] for r in await cur.fetchall()}
            if "safety_state" not in tables:
                return
            async with legacy.execute("SELECT guild_id FROM safety_state WHERE enabled=1") as cur:
                guilds = await cur.fetchall()
            for (guild_id,) in guilds:
                async with legacy.execute("SELECT member_id, role_ids FROM safety_members WHERE guild_id=?", (guild_id,)) as cur:
                    members = await cur.fetchall()
                async with legacy.execute("SELECT channel_id, overwrites FROM safety_channels WHERE guild_id=?", (guild_id,)) as cur:
                    channels = await cur.fetchall()
                # Validate JSON rather than silently discarding malformed backups.
                for _, raw in (*members, *channels):
                    if not isinstance(json.loads(raw), list):
                        raise ValueError("Malformed legacy safety backup")
                async with self.pool.acquire() as c, c.transaction():
                    imported = await c.fetchval("""
                        INSERT INTO rc_safety_legacy_imports VALUES($1)
                        ON CONFLICT DO NOTHING RETURNING guild_id
                    """, guild_id)
                    if imported is not None:
                        await self._save(c, guild_id, members, channels)

    async def _save(self, c, guild_id, members, channels):
        generation = uuid4().hex
        return await c.fetchval("""
            INSERT INTO rc_safety_backups(guild_id,generation,members,channels)
            VALUES($1,$2,$3::jsonb,$4::jsonb)
            ON CONFLICT DO NOTHING RETURNING generation
        """, guild_id, generation, json.dumps(members), json.dumps(channels))

    async def save(self, guild_id, members, channels):
        async with self.pool.acquire() as c, c.transaction():
            return await self._save(c, guild_id, members, channels)

    async def read(self, guild_id):
        async with self.pool.acquire() as c:
            row = await c.fetchrow("""
                SELECT generation,members,channels FROM rc_safety_backups WHERE guild_id=$1
            """, guild_id)
        if row is None:
            return None
        return row["generation"], json.loads(row["members"]), json.loads(row["channels"])

    async def enabled(self, guild_id):
        async with self.pool.acquire() as c:
            return bool(await c.fetchval("SELECT 1 FROM rc_safety_backups WHERE guild_id=$1", guild_id))

    async def any_enabled(self):
        async with self.pool.acquire() as c:
            return bool(await c.fetchval("SELECT 1 FROM rc_safety_backups LIMIT 1"))

    async def clear(self, guild_id, generation):
        async with self.pool.acquire() as c:
            return bool(await c.fetchval("""
                DELETE FROM rc_safety_backups WHERE guild_id=$1 AND generation=$2
                RETURNING guild_id
            """, guild_id, generation))
