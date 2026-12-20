# Rockstar v2 deployment checklist

## 1. Prepare an isolated test deployment

- [ ] Use the development branch `rockstar-v2`, not the live production branch.
- [ ] Create a separate Discord application/bot and a private test guild.
      Do not reuse the production Discord token: startup syncs global commands.
- [ ] Create a separate PostgreSQL database/service for staging.
- [ ] Set the staging bot's `DISCORD_TOKEN` and `DATABASE_URL` as Railway
      variables. Do not paste secrets into the repository.
- [ ] Set `ROCKSTAR_JOIN_CHANNEL_ID` and `ROCKSTAR_LEAVE_CHANNEL_ID` to
      appropriate channels in the test guild so welcome/leave can be tested
      without editing production defaults.
- [ ] Set `ROCKSTAR_TEST_GUILD_ID` to the private test guild's ID for
      guild-only command synchronization. Leave it unset in production.
      Still use a separate Discord application/token for staging.
- [ ] Keep one running bot replica and set the start command to `python bot.py`.
- [ ] Enable the Discord privileged intents needed by the existing bot,
      and invite the test bot with the permissions and role hierarchy required
      for the moderation commands you want to verify.
- [ ] Check startup logs for all cogs loading, the command sync completing,
      and Rockstar's gateway-ready message.
- [ ] Confirm the service stays running and is online in the test guild.

## 2. Test in the private Discord guild

- [ ] Check `/help` navigation, member avatar/info, and welcome/leave.
- [ ] Check owner-only commands, the bot switch, and moderation role hierarchy.
- [ ] Lock and unlock a disposable channel with inherited send permissions;
      restart between actions and verify the original overwrite is restored.
- [ ] With disposable test roles and channels, confirm `/safety on` saves
      their state, then restart the bot and run `/safety off`. Verify the
      original role assignments and channel permission overwrites return.
      Never test safety mode in a live community.
- [ ] Create two RC accounts. Exercise rewards, deposits, withdrawals,
      transfers, overflow, pending payouts and history.
- [ ] Check blackjack hit/stand, coinflip, dice, slots, RPS, duels, mines,
      poker and jackpot. Try expired buttons and repeated clicks.
- [ ] Exercise shop purchases, transactions, collectibles, trades, stocks,
      businesses, and leaderboard totals.
- [ ] Restart during a persistent game/trade and verify recovery.
- [ ] Check `/economyadmin reconcile`; investigate unexplained balances
      rather than automatically adjusting them.
- [ ] Verify roulette, crash, and baccarat commands are absent. For experimental music, check /music status, /play in voice, and /music stop; verify audible playback separately from track lookup.

## 3. Production cutover (owner approval required)

- [ ] Save a verified backup of the production PostgreSQL database and
      preserve any existing SQLite safety backup before changing versions.
- [ ] If the old safety mode is active, restore the original roles/channels
      under the current version before deploying whenever possible. Keep any
      existing legacy snapshot available under `ROCKSTAR_SAFETY_DB_PATH`
      if importing an active backup is necessary.
- [ ] Review the branch comparison and test evidence. Record the production
      commit and current Railway configuration.
- [ ] After the owner approves, deploy the reviewed commit to the existing
      production service, with only one active instance of the production bot.
- [ ] Verify startup, Discord command sync, online status, read-only account
      checks and moderation in a suitable test channel.
- [ ] Review logs and reconciliation. Don't overwrite unexplained ledger
      differences.

## Rollback

If the new release fails, stop the new instance and redeploy the prior known
working commit. Do not run two instances with the same Discord token.
Database migrations and new transactions may remain after a code rollback;
do not drop tables or restore an older database over new user activity
without a deliberate data recovery plan.

Safety snapshots made by v2 live in PostgreSQL. A pre-v2 build that expects
SQLite cannot restore newly created v2 snapshots. Resolve active safety
sessions using a compatible v2 build before a rollback where possible.
