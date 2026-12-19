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
| Music | Automatic public-recording search and native Discord voice playback; independent metadata lookup for indexed Spotify/YouTube track links, playlist CSV import, official listening links and Watch Together; public Audius search and direct track links; optional SoundCloud and Bandcamp links via Lavalink; queue, pause/resume, skip, loop, shuffle, volume, buttons and idle disconnect |
| Existing server tools | Moderation, autorole, welcome/leave, utilities, owner controls, safety backup/restore, eval, help |
| Owner economy controls | Balance adjustments, account inspection, freeze, maintenance, game cancellation and read-only reconciliation |

The interactive `/help` catalog is generated from loaded slash commands.
The current release candidate registers 92 top-level commands/groups across
27 cogs; command groups contain additional subcommands. Music is optional; no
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
   Optional music: configure ROCKSTAR_MUSIC_NODE_URL and
   ROCKSTAR_MUSIC_NODE_PASSWORD (or LAVALINK_PASSWORD) for a Lavalink 4.3+
   node. Enable SoundCloud and Bandcamp; disable arbitrary HTTP and local sources.
   Music queues are in-memory and reset on restart. Native Audius playback
   requires Discord.py voice extras, FFmpeg and libopus (see railpack.json).
   By default /play searches eligible public recordings and plays them in Discord
   voice. Use "song by artist" for exact title/artist matching. Spotify track and
   YouTube video links are resolved using independent MusicBrainz open metadata
   when indexed, with duration and available ISRC checks; no Spotify or YouTube
   audio is extracted by regular /play, and not all songs can be found. MusicBrainz API usage is
   rate-limited; commercial users need an appropriate MusicBrainz plan.
   /music importplaylist accepts a user-supplied UTF-8 CSV with title,artist
   and optional duration_ms,isrc columns (25 songs maximum). Direct Spotify
   and YouTube playlist URLs cannot be imported. /music listenlinks opens official
   listening links and can launch Discord Watch Together; Spotify Listen Along
   uses connected Spotify accounts.
   /music search lists selectable public Audius recordings (or trending tracks).
   Audio startup is confirmed from decoded frames; failed or stalled recordings
   advance without discarding unrelated queued tracks.
   Audius uses the official public API, excludes restricted tracks and
   streams through a bounded memory pipe. No arbitrary user HTTP URLs or
   Lavalink HTTP sources are enabled. Switching between native Audius
   and Lavalink providers requires finishing or stopping the existing queue.
   /music voicetest sends a quiet two-second original tone into a voice
   channel, independent of any music service. The resolver distinguishes
   unsupported audio formats, access rejection, and missing recordings.
   Owner-only /youtubetest (alias /music youtubetest) accepts one authorized, unrestricted YouTube
   video (up to 10 minutes), using the pinned yt-dlp release, Node 24 and native
   FFmpeg playback. Ordinary /play behavior is unchanged. No account cookies
   or credentials are used; rejected requests fail instead of bypassing access
   restrictions. The signed audio URL stays in process memory and is never
   exposed to chat. The command is experimental; provider availability and
   suitable WebM/Opus audio are not guaranteed.
   Command handling lives in cogs/music.py; source selection in
   utils/music_resolver.py; recording metadata in utils/recording_match.py;
   native playback in utils/audius_music.py.
   SoundCloud migrated to AAC HLS; the included Lavalink adapter may not
   support all provider formats. An authorized SoundCloud app would require
   a separately approved modern streaming integration.
   SoundCloud may reject track loading or playback; Audius is the primary
   song-search provider, not a guaranteed catalog of mainstream music.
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

