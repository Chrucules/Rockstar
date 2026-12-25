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
| Protection | Automatic join-burst anti-raid and audit-log anti-nuke on the configured server, private alerts and persistent incident history |
| Existing server tools | Moderation, autorole, welcome/leave, utilities, owner controls, safety backup/restore, eval, help |
| Owner economy controls | Balance adjustments, account inspection, freeze, maintenance, game cancellation and read-only reconciliation |

The interactive `/help` opens a gold-accented terminal dashboard with live
command counts, a module selector, paginated command descriptions and a Home
button. The catalog is generated from loaded slash commands; owner commands
remain hidden from other members. The terminal uses Discord's code-block and
ANSI styling, so its background follows the viewer's Discord theme.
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
  and statistics count both sources. Member payments (/pay) also use the wallet
  first and the bank for any remaining amount. Returns and refunds go to the wallet,
  with overflow retained for `/claimpayouts`.
- Regular economy, marketplace and casino command results are public in the
  invoking channel. Owner/admin controls, detailed history/ledger and profile
  requests, private trade offer lists, personal casino limits/exclusion,
  secret poker cards/RPS moves, and stock-quote confirmations stay private.
  Only the game owner can interact with public blackjack/mines controls.
- `/economyadmin reconcile` reports unexplained ledger differences without
  changing balances.
- Existing `/lock` and `/unlock` save and restore the original @everyone
  send-message permission in PostgreSQL, including inherited permissions.
  Legacy locks that have no saved snapshot retain the old explicit-unlock
  behavior.
- `/removerole user role` removes an existing role without toggling or assigning
  it. Both the moderator and Rockstar need Manage Roles, and both the target's
  highest role and selected role must rank below theirs. Partial names, role IDs
  and autocomplete are supported; managed roles and protected owners are excluded.
- The existing `/safety` command saves its recovery snapshot in PostgreSQL
  before modifying Discord. Failed restoration preserves the backup for retry.
- `/ragebait` saves a guild-scoped moderation session and original server
  nickname before applying and verifying a random 14-character keyboard-spam
  server nickname, brief timeouts and deletion
  of new messages in channels where both the moderator and bot can manage
  messages. Sessions survive restarts; `/unragebait` stops the session and
  restores the saved nickname if it has not been changed separately. Failed
  nickname restoration leaves a backup for retry. Both commands require
  Moderate Members, Manage Messages and Manage Nicknames and respect role hierarchy.
- `ROCKSTAR_SAFETY_DB_PATH` is an optional **legacy import** path. Active
  SQLite snapshots are imported once per guild when present; the old file is
  left untouched. If an old ephemeral file was lost, its original data cannot
  be reconstructed automatically.
- Session-based entertainment views may expire or reset after a restart.


## Automatic anti-raid and anti-nuke

Protection runs automatically in Rockstar's designated server, not other
guilds. There are no protection slash commands or enablement steps. The target
is `ROCKSTAR_PROTECTION_GUILD_ID` when set, the test guild in staging, or the
guild containing Rockstar's configured welcome channel. The discovered guild
is pinned in PostgreSQL so channel deletion does not disable it.

- Anti-raid: five distinct human joins in 15 seconds start a five-minute raid
  response. Rockstar attempts a ten-minute timeout on recent and subsequent
  arrivals with accounts younger than 24 hours.
- Anti-nuke: three suspicious attributed audit actions in 15 seconds trigger
  removal of manageable roles with dangerous permissions. The server owner,
  Rockstar owner and Rockstar itself are exempt; ordinary administrators
  are not. Prior explicitly trusted accounts and saved thresholds are retained.
- Previously saved alert channels are retained. Optionally configure a private
  `ROCKSTAR_PROTECTION_LOG_CHANNEL_ID`; otherwise alerts are attempted via DM
  to the server owner. Recent incidents and removed role IDs persist in PostgreSQL.
- Grant View Audit Log and Manage Roles for anti-nuke, Moderate Members for
  anti-raid, and position Rockstar above roles it needs to contain.
- Audit actions arrive after damage has occurred; no automatic restoration,
  bans or server wipes are performed. Rockstar additionally attributes its
  successful kick, ban, lock and dangerous role commands to their human
  invokers. Actions by other bots are attributed to those bots.
- Burst windows reset on restart. Discord hierarchy/managed roles cannot be
  bypassed. Protection does not replace native AutoMod, MFA or backups.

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
