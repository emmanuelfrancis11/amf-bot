# AMFBot — Auto Message Forwarder

A Telegram bot that copies messages from **source** channels to **destination**
channels using **your own** Telegram account. You control it entirely through a
chat with the bot: log in with your phone number + OTP, build forwarding rules,
and toggle forwarding on/off.

## How it works

Two layers run in one process:

- **The bot** (Bot API, via `@BotFather` token) — the command menu you interact with.
- **A per-user userbot** (MTProto) — your account, logged in via phone+OTP. This is
  the layer that actually reads source channels and posts to destinations, because
  a normal bot can't read channels it isn't an admin of. Your session string is
  stored locally in SQLite; `/logout` deletes it.

```
you ──/commands──▶ AMFBot ──manages──▶ your account (userbot) ──copies──▶ destinations
                     │
                     └── SQLite (users, rules, chats, keywords)
```

## Setup

1. **Get API credentials** at https://my.telegram.org → *API development tools*.
   Note your `API_ID` and `API_HASH`.
2. **Create a bot** with [@BotFather](https://t.me/BotFather) and copy its token.
3. Configure:
   ```bash
   cd ~/amf-bot
   cp .env.example .env
   # edit .env: API_ID, API_HASH, BOT_TOKEN  (optionally ADMIN_IDS to restrict access)
   pip install -r requirements.txt
   ```
4. **Run:**
   ```bash
   python bot.py
   ```

## Usage

Open your bot in Telegram and:

1. `/login` — send your phone (`+1415...`), then the code Telegram sends you.
   ⚠️ Type the code with **spaces between digits** (`1 2 3 4 5`) so Telegram
   doesn't auto-cancel it for being posted in a chat. If you have 2FA, it'll ask
   for your password next.
2. `/add_rule` — name a rule; it becomes the *selected* rule.
3. `/source` / `/destination` — the bot lists your channels/groups with a numbered
   keyboard (your **pinned** chats show first at the top). Tap the numbers, then
   **Done**. Anything not in the list can be added by tapping *Type manually* and
   sending `@name` / id / `t.me/...`.
4. `/start_forwarding` — go live. New messages in sources are copied to destinations.
5. `/forward_old` — optionally backfill: copy the last N historical messages from
   each source into the destinations.

### All commands

| Command | Does |
|---|---|
| `/start` | Intro |
| `/login` / `/logout` | Sign in (phone+OTP) / sign out and wipe data |
| `/add_rule` `/rules` `/set_rule` `/edit_rule` `/delete_rule` `/toggle_rule` | Manage rules |
| `/source` `/destination` `/remove_source` `/remove_destination` | Manage channels on the selected rule |
| `/whitelist_keywords` `/blacklist_keywords` | Filter which messages get forwarded |
| `/start_forwarding` `/stop_forwarding` | Turn the engine on/off |
| `/forward_old` | Backfill the last N messages from each source |
| `/config` | Full dump of every rule |
| `/cancel` | Abort the current step |

### Rules

A **rule** = a set of sources → a set of destinations, plus options set via
`/edit_rule`:

- **send mode** (`mode copy` / `mode forward`): `copy` re-posts cleanly with no
  attribution; `forward` shows *"Forwarded from"*.
- **content mode** (`content all|text|photo|video|media|admin`): choose *what* gets
  forwarded — everything, text-only, photos only, videos only, any media, or only
  posts made by an admin of the source (useful for groups).
- **delete sync** (`deletes on` / `deletes off`): when a message is deleted in the
  source, delete the forwarded copy in the destinations too. (Only affects messages
  forwarded while this was on; the account must be able to delete in the destination.)
- **delay** (`delay <seconds>`): wait N seconds before forwarding each message.
- **URL preview** (`preview on` / `preview off`): toggle link previews on copies.
- **remove links** (`links off` / `links on`): strip URLs out of the text.
- **text replacements** (`replace old => new`, `replace clear`): find-and-replace
  on the message text (empty `new` deletes the found text — e.g. remove a promo
  line). Runs on every forwarded message.
- **whitelist** (`/whitelist_keywords`): if set, only messages containing one of
  the words are forwarded.
- **blacklist** (`/blacklist_keywords`): messages containing any of the words are
  skipped.

See everything for every rule with `/config`.

You can have many rules; each is independently active/inactive and all active,
fully-configured rules run at once.

## Running as an always-on service (macOS)

The bot runs 24/7 via a launchd agent at
`~/Library/LaunchAgents/com.amfbot.forwarder.plist`. It starts automatically when
you log in and auto-restarts if it crashes (`KeepAlive`). Logs stream to `bot.log`.

```bash
# status / pid
launchctl print gui/$(id -u)/com.amfbot.forwarder | grep -E 'state|pid'

# restart after a code change
launchctl kickstart -k gui/$(id -u)/com.amfbot.forwarder

# stop / start
launchctl bootout    gui/$(id -u) ~/Library/LaunchAgents/com.amfbot.forwarder.plist
launchctl bootstrap  gui/$(id -u) ~/Library/LaunchAgents/com.amfbot.forwarder.plist

# tail logs
tail -f ~/amf-bot/bot.log
```

**Caveat:** a launchd *agent* only runs while your macOS user is logged in — it
survives app quits and crashes, but not a full shutdown/logout or a reboot that
stops at the login screen. For true always-on (survives reboots, no one logged in),
deploy `bot.py` to a small VPS or a host like Railway instead.

## Notes & limits

- Use an account and channels **you own or are permitted to mirror**. Respect
  Telegram's Terms of Service and the source channels' rights.
- Media and albums are copied per-message. Very high-volume sources may hit
  Telegram flood limits; the engine logs and skips on error rather than crashing.
- Everything is stored locally in `amf.db`. Keep it private — it contains your
  login session.

## Files

- `bot.py` — command menu, conversation flows, startup
- `forwarder.py` — userbot management + the forwarding engine
- `database.py` — SQLite persistence
- `config.py` — env/config loading
