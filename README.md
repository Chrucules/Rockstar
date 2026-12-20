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
| Music (experimental) | /play for supported track names and URLs; /music status, queue, nowplaying, pause, resume, skip, stop, volume, shuffle and loop |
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


## Experimental music

Rockstar uses [Lavalink](https://github.com/lavalink-devs/Lavalink) 4.2.2 and
Wavelink 3.5.2. Lavalink contains Lavaplayer, the playback engine used by
[JMusicBot](https://github.com/jagrosh/MusicBot). No JMusicBot code or separate
Discord bot is running. The official [YouTube source](https://github.com/lavalink-devs/youtube-source)
plugin 1.18.2 is configured alongside SoundCloud and Bandcamp.

Railpack installs Java 21. After Discord is ready, Rockstar downloads the pinned
Lavalink release and starts a private node on 127.0.0.1 with a generated
password. Old external Lavalink variables are ignored. Audio failures do not
block the other cogs. Java increases Railway resource use; no separate API
subscription or service is required.

Test /music status, then join a regular voice channel and use /play with a
song title or supported HTTPS URL. Try the SoundCloud search option if YouTube
fails. A search result or a queued track is not proof of audible playback.
The user must have rights to stream the selected audio. Unsupported URL
hosts, direct HTTP streams, local files, and private addresses are rejected.
Queues are in-memory and reset on restart.
