# Highrise Ultimate Game Bot

Modular, event-driven Python bot for Highrise rooms using the official `highrise-bot-sdk`, **Google Firebase Cloud Firestore** (`firebase-admin`) persistence, centralized ID-based permissions, prefix-free commands, virtual economy, moderation, Superman owner-following mode, and multiplayer mini-games.

## Key Highlights

- **Zero Command Prefixes**: All commands work naturally without `!`, `/`, or `.` (`help`, `kickall`, `kickall confirm`, `kick Hawkar`, `mod add Hawkar`, `superman on`, `give Hawkar 500`, `start quiz`). Prefixed inputs and ordinary room conversation are safely ignored.
- **Strict Permission Model**:
  - `OWNER`: Verified strictly by permanent Highrise user ID from `OWNER_ID` (never by username alone).
  - `MODERATOR`: Appointed/removed by the owner and stored by permanent Highrise `user_id` in Cloud Firestore. Can `kick`, `mute`, `unmute`, and view `modhelp`. Cannot run `kickall`, manage moderators, adjust Coins, toggle Superman mode, or shut down the bot.
  - `PLAYER`: Can use public commands, play mini-games, claim daily Coins, and inspect profiles/leaderboards.
- **Multiplayer Game Engine (`games/`)**:
  - `QuizGame` (timed multiple-choice rounds, scoring, winner payout)
  - `NumberGuessingGame` (higher/lower hints, per-player attempt limit, winner payout)
  - `EliminationGame` (lobby registration, timed random eliminations, survivor payout)
  - `TruthOrDareGame` (shuffled non-repeating decks + standalone `truth` / `dare` draws)
  - `ChallengeGame` + `RandomPlayerSelector` (non-repeating random player selection, owner-verified challenge completion awards)
  - Enforces single active game mutual exclusion, lobby join timers, cleanup on stop/shutdown/leave, and persistent `game_history` / `game_players` tracking.
- **Virtual Economy & Profiles**:
  - Virtual `Coins` ledger (not official Highrise Gold or Diamonds).
  - Atomic Firestore transactions (`@firestore.transactional`), negative-balance prevention, UTC-day daily reward deduplication, and `reference_id` document uniqueness to prevent race conditions and duplicate game payouts.
- **Production Operations**:
  - Secret-redacting logger (tokens, PEM private keys, and `FIREBASE_SERVICE_ACCOUNT_JSON` masked).
  - Firestore TTL-leased singleton lock (`bot_locks`) + local PID file lock to prevent duplicate bot instances against the same room.
  - Exponential backoff reconnect loop + graceful `SIGINT`/`SIGTERM` shutdown.

## Verified Highrise SDK Behavior & Limitations

Before implementation, `highrise-bot-sdk==25.1.0` was inspected directly (`highrise/__init__.py`, `highrise/__main__.py`, `highrise/models.py`, `highrise/webapi.py`, `highrise/models_webapi.py`):

- **Bot base & runner**: Subclasses `highrise.BaseBot` and connects via `highrise.__main__.bot_runner(bot, room_id, api_key)`. Because `highrise-bot-sdk==25.1.0` depends on `pendulum<3.0.0` (which requires `distutils` removed in Python 3.12+) and `highrise/__main__.py` imports `pkg_resources`, `requirements.txt` includes `setuptools<81`, and `runtime.txt` / `render.yaml` target Python `3.11.11`.
- **Mute / Unmute limitation**: `ModerateRoomRequest` (`highrise.moderate_room(user_id, action, action_length)`) only supports `action` values `"kick"`, `"ban"`, `"unban"`, and `"mute"` — there is no `"unmute"` action in `ModerateRoomRequest`, even though `RoomModeratedEvent` lists `"unmute"`.
  - When `unmute <username>` is executed, the bot immediately removes the player's internal bot mute status and issues `moderate_room(target_user_id, "mute", action_length=1)` as the closest SDK-supported way to overwrite/expire an active room mute after 1 second (gracefully handling any API rejection).
- **Superman Mode**: Never claims to track physical touchscreen taps. Listens strictly to Highrise `on_user_move(user, destination)` events, filters exclusively for `user.id == OWNER_ID`, validates `Position` / `AnchorPosition`, applies cooldown rate-limiting, and moves using `highrise.teleport(...)` / `highrise.walk_to(...)`.

## Project Structure

```text
highrise_game_bot/
├── main.py
├── config.py
├── requirements.txt
├── runtime.txt
├── .env.example
├── .gitignore
├── render.yaml
├── README.md
├── bot/
│   ├── __init__.py
│   ├── connection.py
│   ├── events.py
│   └── movement.py
├── commands/
│   ├── __init__.py
│   ├── router.py
│   ├── player.py
│   ├── owner.py
│   ├── moderator.py
│   └── games.py
├── systems/
│   ├── __init__.py
│   ├── permissions.py
│   ├── moderation.py
│   ├── superman.py
│   ├── economy.py
│   ├── profiles.py
│   └── leaderboard.py
├── games/
│   ├── __init__.py
│   ├── manager.py
│   ├── truth_dare.py
│   ├── quiz.py
│   ├── guessing.py
│   ├── elimination.py
│   └── challenges.py
├── database/
│   ├── __init__.py
│   ├── db.py
│   ├── models.py
│   ├── migrations.py
│   ├── migrate_to_firestore.py
│   └── repositories.py
├── utils/
│   ├── __init__.py
│   ├── logger.py
│   ├── helpers.py
│   └── messages.py
└── tests/
    ├── __init__.py
    ├── conftest.py
    ├── test_commands.py
    ├── test_economy.py
    ├── test_firebase.py
    ├── test_games.py
    └── test_permissions.py
```

## No-Prefix Command Reference

### Player Commands
| Command | Description |
| :--- | :--- |
| `help` | Show commands available for your permission role |
| `games` | List available mini-games and active session status |
| `rules` | Display room rules |
| `profile` | Show your player profile (`Rank`, `Coins`, `Wins`, `Losses`, `Challenges`) |
| `balance` | Show your current Coins balance |
| `daily` | Claim daily Coin reward (once per UTC day) |
| `top` | Show richest players leaderboard |
| `stats` | Show room game statistics and top winners |
| `join` | Join the currently open game |
| `leave` | Leave the current game |
| `truth` | Draw a random Truth question |
| `dare` | Draw a random Dare challenge |
| `challenge` | View or request your assigned personal challenge |
| `guess <number>` | Submit a number guess during a guessing game |
| `answer <answer>` | Submit an answer during a Quiz (`A`/`B`/`C`/`D` or text) or Truth/Dare prompt |
| `rank` | Display your current rank tier |
| `online` | Display room connection info, active game, and user count |

### Moderator Commands (Moderator + Owner)
| Command | Description |
| :--- | :--- |
| `modhelp` | View moderation command help |
| `kick <username>` | Kick an eligible player (protects bot, owner, and fellow moderators from non-owners) |
| `mute <username> [seconds]` | Mute a player for the configured duration |
| `unmute <username>` | Clear internal bot mute and send 1-second SDK mute override |

### Owner-Only Commands (`OWNER_ID`)
| Command | Description |
| :--- | :--- |
| `start quiz` / `start truth` / `start dare` / `start elimination` / `start guessing` / `start challenge` | Open a game lobby |
| `startnow` | Start the current game lobby immediately |
| `stop` | Cancel or stop the currently running game |
| `complete <username>` | Mark a player's challenge completed and grant reward Coins |
| `kickall` | Request confirmation to kick all eligible non-owner, non-bot users currently in the room |
| `kickall confirm` | Execute `kickall` within the confirmation window and report actual successes/failures |
| `mod add <username>` | Appoint a moderator by permanent user ID |
| `mod remove <username>` | Remove a moderator by permanent user ID |
| `mods` | List all configured moderators |
| `give <username> <amount>` | Add Coins to a player |
| `remove <username> <amount>` | Deduct Coins from a player (blocks negative balances) |
| `setcoins <username> <amount>` | Set a player's exact Coins balance |
| `announce <message>` | Broadcast a room-wide announcement |
| `superman on` / `superman off` / `superman status` | Toggle or inspect owner-following mode |
| `shutdown` | Stop active games cleanly, release locks, and shut down |

## Local Setup

1. Install Python `3.11` (recommended because `highrise-bot-sdk==25.1.0` requires `pendulum<3.0.0`, which lacks Python 3.12+ prebuilt wheels) and enable **Cloud Firestore** in your Firebase project.
2. Create and activate a virtual environment:
   ```powershell
   cd highrise_game_bot
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```
3. In Firebase Console -> **Project Settings** -> **Service Accounts**, generate a private key JSON file. **Do not commit the JSON file to Git.**
4. Copy `.env.example` to `.env` and fill in `HIGHRISE_BOT_TOKEN`, `HIGHRISE_ROOM_ID`, `OWNER_ID`, and `FIREBASE_SERVICE_ACCOUNT_JSON` (raw single-line JSON string or base64-encoded JSON).
5. Start the bot (Firestore metadata initializes automatically on startup):
   ```powershell
   python main.py
   ```
6. Run the unit tests locally with mocked Highrise SDK & stateful in-memory Firestore client:
   ```powershell
   pytest -v
   ```

## Migrating Existing SQLite or PostgreSQL Data to Firestore

If you have historical bot data in SQLite or an older PostgreSQL database, transfer it without losing records using `database/migrate_to_firestore.py` (with `FIREBASE_SERVICE_ACCOUNT_JSON` set in your environment):

```powershell
# Preview counts without writing:
python -m database.migrate_to_firestore --sqlite path/to/old_bot.db --dry-run

# Migrate from SQLite (uses Python built-in sqlite3):
python -m database.migrate_to_firestore --sqlite path/to/old_bot.db

# Migrate from legacy PostgreSQL (requires temporary `pip install asyncpg` in migration shell):
python -m database.migrate_to_firestore --postgres-url postgresql://user:pass@host:5432/dbname
```

## Deploying on Render

1. Push this repository to GitHub (`.gitignore` excludes `.env`, `*.db`, and Firebase credential JSON files).
2. Create a Blueprint in Render from `render.yaml`, or manually create a **Background Worker**:
   - **Build Command**: `pip install -r requirements.txt`
   - **Start Command**: `python main.py`
   - **Environment Variables**: `PYTHON_VERSION=3.11.11`, `HIGHRISE_BOT_TOKEN`, `HIGHRISE_ROOM_ID`, `OWNER_ID`, `FIREBASE_SERVICE_ACCOUNT_JSON`, `LOG_LEVEL=INFO`
3. Auto-deploy is enabled (`autoDeploy: true`). Keep all tokens and Firebase service account JSON inside Render's secret environment variable settings — never commit `.env` or `.json` keyfiles.

### Important Hosting Note (Free Testing vs. Continuous 24/7 Hosting)

- **Render Free Web Services** are **not** suitable for a persistent WebSocket game bot: free Web Services spin down/sleep when idle and have ephemeral local filesystems.
- **Render Free Background Workers** are **not available** on Render's free tier.
- For reliable **24/7 continuous uptime**, run this bot as a **paid Render Background Worker** (`starter` or higher in `render.yaml`) backed by persistent **Google Firebase Cloud Firestore**.
