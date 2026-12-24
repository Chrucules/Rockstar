"""Small, guild-scoped sliding windows and persistent protection configuration."""
import json
from collections import OrderedDict
from dataclasses import asdict, dataclass, replace

# Actions that can damage guild structure, privileges, or membership.
NUKE_ACTIONS = frozenset({
    "guild_update", "channel_create", "channel_update", "channel_delete",
    "overwrite_create", "overwrite_update", "overwrite_delete",
    "role_create", "role_delete", "kick", "ban", "bot_add",
    "webhook_create", "webhook_update", "webhook_delete",
    "thread_delete", "integration_delete", "automod_rule_delete",
    "member_prune",
})
DANGEROUS_PERMISSIONS = (
    "administrator", "manage_guild", "manage_channels", "manage_roles",
    "manage_webhooks", "ban_members", "kick_members", "moderate_members",
    "manage_messages", "manage_threads", "manage_events", "manage_guild_expressions",
    "mention_everyone",
)


def dangerous(permissions):
    return any(getattr(permissions, name, False) for name in DANGEROUS_PERMISSIONS)


def audit_weight(entry, threshold):
    """Use attributed audit actions; never guess at the responsible member."""
    action = entry.action.name
    if action == "role_update":
        before = getattr(entry.before, "permissions", None)
        after = getattr(entry.after, "permissions", None)
        # A permission change, not ordinary cosmetic edits.
        return int(before is not None and after is not None and before != after
                   and (dangerous(before) or dangerous(after)))
    if action == "member_role_update":
        # Cosmetic roles are not a nuke signal.
        roles = (*getattr(entry.before, "roles", []), *getattr(entry.after, "roles", []))
        return int(any(dangerous(role.permissions) for partial in roles
                       if (role := entry.guild.get_role(partial.id)) is not None))
    if action == "member_prune":
        return min(threshold, max(0, getattr(entry.extra, "members_removed", 0)))
    return int(action in NUKE_ACTIONS)


@dataclass(frozen=True)
class Settings:
    enabled: bool = False
    channel_id: int = 0
    threshold: int = 5
    window: int = 15
    enforce: bool = True
    age_hours: int = 24
    trusted: tuple = ()


def defaults(module):
    return Settings(threshold=3 if module == "antinuke" else 5)


class Windows:
    """Bounded, unique-event bursts. Timestamp is server-side or monotonic."""
    def __init__(self, max_keys=2000):
        self.max_keys = max_keys
        self.events = OrderedDict()

    def add(self, key, now, event_id, window, weight=1):
        entries = self.events.pop(key, {})
        entries = {eid: (ts, w) for eid, (ts, w) in entries.items()
                   if now - window <= ts <= now}
        entries.setdefault(event_id, (now, weight))
        self.events[key] = entries
        while len(self.events) > self.max_keys:
            self.events.popitem(last=False)
        # Callers clear on thresholds (max configured threshold 30).
        return sum(w for _, w in entries.values()), list(entries)

    def clear(self, key):
        self.events.pop(key, None)

    def clear_guild(self, guild_id):
        for key in list(self.events):
            if key == guild_id or isinstance(key, tuple) and key[0] == guild_id:
                self.events.pop(key, None)


class ProtectionStore:
    def __init__(self, pool):
        self.pool = pool

    async def initialize(self):
        async with self.pool.acquire() as conn:
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS rc_protection_settings (
                    guild_id BIGINT NOT NULL, module TEXT NOT NULL,
                    settings JSONB NOT NULL, PRIMARY KEY(guild_id, module)
                );
                CREATE TABLE IF NOT EXISTS rc_protection_binding (
                    welcome_channel_id BIGINT PRIMARY KEY, guild_id BIGINT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rc_protection_incidents (
                    id BIGSERIAL PRIMARY KEY, guild_id BIGINT NOT NULL,
                    module TEXT NOT NULL, details TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                CREATE INDEX IF NOT EXISTS rc_protection_incidents_idx
                    ON rc_protection_incidents(guild_id,module,id DESC);
            """)
            rows = await conn.fetch("SELECT guild_id,module,settings FROM rc_protection_settings")
        return {(r["guild_id"], r["module"]):
                replace(defaults(r["module"]), **{
                    **json.loads(r["settings"]),
                    "trusted": tuple(json.loads(r["settings"]).get("trusted", [])),
                }) for r in rows}

    async def bound_guild(self, welcome_channel_id):
        async with self.pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT guild_id FROM rc_protection_binding WHERE welcome_channel_id=$1",
                welcome_channel_id)

    async def bind_guild(self, welcome_channel_id, guild_id):
        async with self.pool.acquire() as conn:
            # Never switch to a different guild silently once bound.
            return await conn.fetchval("""
                INSERT INTO rc_protection_binding(welcome_channel_id,guild_id)
                VALUES($1,$2) ON CONFLICT(welcome_channel_id) DO UPDATE
                SET guild_id=rc_protection_binding.guild_id RETURNING guild_id
            """, welcome_channel_id, guild_id)

    async def save(self, guild_id, module, settings):
        async with self.pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO rc_protection_settings VALUES($1,$2,$3::jsonb)
                ON CONFLICT(guild_id,module) DO UPDATE SET settings=EXCLUDED.settings
            """, guild_id, module, json.dumps(asdict(settings)))

    async def incident(self, guild_id, module, details):
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute("""
                INSERT INTO rc_protection_incidents(guild_id,module,details) VALUES($1,$2,$3)
            """, guild_id, module, details)
            await conn.execute("""
                DELETE FROM rc_protection_incidents WHERE guild_id=$1 AND module=$2 AND id IN (
                    SELECT id FROM rc_protection_incidents WHERE guild_id=$1 AND module=$2
                    ORDER BY id DESC OFFSET 100
                )
            """, guild_id, module)

    async def recent(self, guild_id, module):
        async with self.pool.acquire() as conn:
            return await conn.fetch("""
                SELECT details,created_at FROM rc_protection_incidents
                WHERE guild_id=$1 AND module=$2 ORDER BY id DESC LIMIT 5
            """, guild_id, module)
