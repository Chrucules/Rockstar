# ⭐ Rockstar

A Discord bot with moderation, utilities, entertainment, and a server-scoped
fictional economy. Rockstar Credits (RC) are in-bot points only: they are not
real money, purchasable currency, or redeemable for anything of monetary value.

## Project overview

| Area | Commands and features |
| --- | --- |
| Economy | Wallet, bank, transfers, daily/weekly/work/beg/crime rewards, quests, transaction history, pending payout claims, leaderboard, net worth, profile, achievements |
| Casino | Hit/stand blackjack, coinflip, dice, slots, rock-paper-scissors, RPS and coinflip duels, mines, poker, jackpot, game history, statistics and player limits |
| Assets | Businesses, simulated stocks, shop, inventory, collectibles, gifting, trades and cosmetics |
| Entertainment | 8-ball, would-you-rather, truth-or-dare, ship, number guessing, tic-tac-toe, connect four, hangman, Wordle-style guessing, trivia, quizzes, memes and fun-game stats |
| Giveaways | Free entry, enter/leave buttons, live counts, automatic winner announcements, staff end/cancel/reroll, persistent across restarts |
| Protection | Opt-in join-burst anti-raid and audit-log anti-nuke, private alerts, owner-controlled settings and persistent incident history |
| Existing server tools | Moderation, autorole, welcome/leave, utilities, owner controls, safety backup/restore, eval, help |
| Owner economy controls | Balance adjustments, account inspection, freeze, maintenance, game cancellation and read-only reconciliation |

The interactive `/help` catalog is generated from loaded slash commands.
The current release registers commands across loaded cogs; command groups contain additional subcommands. No
roulette, crash, baccarat, XP leveling, or ticket system is included.

## Architecture

```
Discord slash commands / interactions
        |
bot.py (startup, command switch, errors)
        |
cogs/ (feature-specific commands and views)
        |
utils/ (transaction, game, permission and accounting logic)
        |
PostgreSQL (guild-scoped balances, ledger, games, assets, owner state)
```

- `bot.py` loads the economy connection first, then all other cogs, and syncs
  commands only if every cog loads.
- Account mutations, stakes and payouts use transactions and unique operation
  IDs. Casino wagers use wallet credits first, then bank credits; daily limits
  and statistics count both sources. Returns and refunds go to the wallet,
  with overflow retained for `/claimpayouts`.
- `/economyadmin reconcile` reports unexplained ledger differences without
  changing balances.
- Existing `/lock` and `/unlock` save and restore the original @everyone
  send-message permission in PostgreSQL, including inherited permissions.
  Legacy locks that have no saved snapshot retain the old explicit-unlock
  behavior.
- The existing `/safety` command saves its recovery snapshot in PostgreSQL
  before modifying Discord. Failed restoration preserves the backup for retry.
- `ROCKSTAR_SAFETY_DB_PATH` is an optional **legacy import** path. Active
  SQLite snapshots are imported once per guild when present; the old file is
  left untouched. If an old ephemeral file was lost, its original data cannot
  be reconstructed automatically.
- Session-based entertainment views may expire or reset after a restart.


## Anti-raid and anti-nuke

Both modules are per server and disabled until explicitly enabled by the Discord
server owner or Rockstar owner. Use a private staff text channel for alerts.

- `/antiraid on channel:#security-logs`: by default, five distinct human joins
  in 15 seconds start a five-minute raid response. Rockstar attempts a 10-minute
  Discord timeout on recent and subsequent arrivals whose accounts are younger
  than 24 hours. Set `age_hours:0` to include every new arrival, or
  `enforce:false` to monitor without punishment. This does not prevent joining or
  automatically ban members.
- `/antinuke on channel:#security-logs`: by default, three suspicious audit-log
  actions by the same actor in 15 seconds trigger removal of manageable roles
  with dangerous permissions. Actions include rapid channel/role changes,
  bans/kicks, webhooks, bot additions and privileged role changes. Set
  `enforce:false` for an alert-only trial. The server owner, Rockstar owner and
  Rockstar itself are always exempt; ordinary administrators are not.
- `/antinuke trust user:@member` / `/antinuke untrust user:@member` configure explicit
  exemptions. Use sparingly: trusted accounts can bypass detection.
- Both command groups have `status` and `off` subcommands. Settings and the latest
  100 incidents per module/server persist in PostgreSQL. Live burst windows and
  cooldowns reset on restart. Incidents include removed role IDs for manual review.

Grant View Audit Log and Manage Roles for anti-nuke, Moderate Members for
anti-raid, and alert-channel View Channel, Send Messages and Embed Links.
Position Rockstar's role above the members/roles it must contain. Discord
hierarchy and managed roles cannot be bypassed. Alerts fall back to an attempted
DM to the server owner if the configured channel is unavailable. Audit events
arrive after the action: damage already done is not automatically undone.
Actions performed through other bots are attributed to those bots, not their
human command users. Rockstar additionally attributes its own successful /kick, /ban, /lock and dangerous /role changes to their invokers. Anti-raid/anti-nuke is best-effort and does not replace
Discord's native AutoMod, verification, MFA or backups. Disable protection or
use alert-only mode during sanctioned bulk server changes.

## Running locally

Python 3.12 and PostgreSQL are used by the integration tests.

1. Install dependencies: `python -m pip install -r requirements.txt`.
2. Configure `DISCORD_TOKEN` and `DATABASE_URL` in your environment. Never
   commit real credentials or use the live token/database for testing.
   For a separate welcome/leave channel, optionally set
   `ROCKSTAR_JOIN_CHANNEL_ID` and `ROCKSTAR_LEAVE_CHANNEL_ID` to channel IDs
   in the test guild. If unset the original configured channels remain in use.
   Set `ROCKSTAR_TEST_GUILD_ID` only for a staging bot to synchronize
   commands to a private guild instead of globally.
3. Start the bot: `python bot.py`.

For unit tests and disposable database integration tests, set
`ROCKSTAR_TEST_DATABASE_URL` to an isolated test PostgreSQL instance and run:

```sh
python -m compileall -q bot.py cogs utils tests
python -m unittest discover -s tests -v
```

Without a test database, database-backed tests are skipped, so an offline
pass alone is not a full integration pass.

## Deployment

See [DEPLOYMENT.md](DEPLOYMENT.md) for staging, verification and production
cutover. The development branch is `rockstar-v2`; keep the live Railway
service on its existing branch until the owner approves the rollout.
