# ali's adm house Discord Bot

A `discord.py` bot for **ali's adm house**. It provides private support tickets, customer vouches, proof submissions, shop status and welcome/goodbye messages, plus staff moderation tools. A small Flask web server exposes health-check routes for hosting platforms.

## Features

- Private categorized support tickets, staff claim buttons, inactivity auto-close, and transcript exports to the mod log.
- Customer vouches through slash command `/vouch` or prefix command `!vouch`.
- Proof-image submissions through `/proof`. The image is posted as submitted; if `watermark.png` exists beside `bot.py`, the bot applies it centered.
- Configurable shop status and welcome/goodbye channel.
- Staff tools for announcements, warnings, message cleanup, role assignment, timeouts, kicks, bans and channel locks, with centralized moderation logs.
- Honeypot moderation with configurable bypass roles, kick/message-delete enforcement, permission diagnostics, and a private mod-log audit trail.
- Per-server PostgreSQL configuration with connection retries and persisted shop-status cooldowns.
- PostgreSQL-backed order tracking (/createorder, /orders, /orderstatus) with customer status DMs.
- Staff activity reporting (/staffstats) and moderation appeal submission/review (/appeal, /reviewappeal).
- Anti-spam protection for rapid/duplicate messages and join-raid alerts (alerts only; no automatic mass-kicks).
- Scheduled encrypted PostgreSQL backups through GitHub Actions (requires repository secrets).
- `/` and `/health` HTTP endpoints for hosting health checks.

## Commands

| Command | Who can use it | Purpose |
|---|---|---|
| `/setup` | Server Administrator | Configure the ticket panel channel, ticket category, optional staff role and optional vouch channel. |
| `/setupstatus` | Server Administrator | Set the shop status channel. |
| `/setupjoins` | Server Administrator | Set the welcome/goodbye channel and optional customer role. |
| `/setupmodlog` | Server Administrator | Configure the moderation and ticket transcript log channel. |
| `/setuphoneypot` | Server Administrator | Configure the honeypot channel and up to ten hidden bypass roles. |
| `/testhoneypot` | Server Administrator | Check honeypot permissions without kicking anyone. |
| `/dbstatus` | Server Administrator | Check PostgreSQL connectivity and the number of saved server configurations. |
| `/exportconfig` | Server Administrator | Download a private JSON backup of this server's configuration. |
| `/importconfig` | Server Administrator | Restore this server's settings from a JSON backup downloaded with `/exportconfig`. |
| `/createorder` | Staff | Create a customer order with optional amount and send the customer a private notification. |
| `/orders` | Staff | View the latest 15 orders, optionally filtered by status. |
| `/orderstatus` | Staff | Set an order to pending, processing, completed or cancelled; the customer is notified by DM. |
| `/staffstats` | Staff | View tracked staff actions and completed orders over the last 30 days. |
| `/appeal` | Everyone | Submit a moderation appeal privately. |
| `/reviewappeal` | Staff | Accept or deny a pending appeal and DM the member. |
| `/setupproof` | Server Administrator | Set the proof submission channel. |
| `/ticketpanel` | Staff | Send the support ticket panel to a channel. Ticket openers select General Support, Custom Order, Payment, Technical Help, or Other. Staff can claim tickets; closed and inactive tickets export transcripts to the mod log. Inactive tickets close after 48 hours. |
| `/ping` | Everyone | Check bot latency. |
| `/proof` | Everyone | Submit a proof image. |
| `/vouch` | Everyone | Post a customer vouch. |
| `!vouch` | Everyone | Prefix-command alternative for posting a customer vouch. |
| `/vouchcount` | Everyone | Check the total vouch count. |
| `/status` | Staff | Update the shop status. |
| `/say` | Staff | Send an announcement to a selected channel. |
| `/warn` | Staff | Warn a server member. |
| `/clear` | Staff | Delete a selected number of recent messages (up to 100). |
| `/giverole` | Staff | Give a role to a server member. |
| `/mute` | Staff | Timeout a member for a specified duration (up to 28 days). |
| `/unmute` | Staff | Remove a member's timeout. |
| `/kick` | Staff | Kick a server member. |
| `/ban` | Staff | Ban a user. |
| `/unban` | Staff | Unban a user by Discord user ID. |
| `/lockchannel` | Staff | Lock a text channel. |
| `/unlockchannel` | Staff | Unlock a text channel. |

**Staff access:** the bot accepts server Administrators, members with the configured staff role, or (when no staff role is configured) members with Manage Channels. The four `/setup*` configuration commands require Administrator.

## Requirements

- Python 3.10 or newer (the repository runtime is Python 3.11.9).
- A Discord application and bot token.
- The bot invited to your server with the `bot` and `applications.commands` OAuth2 scopes.

### Discord Developer Portal

Under **Bot → Privileged Gateway Intents**, enable:

- **Server Members Intent**
- **Message Content Intent**

The bot requests both intents. Message Content is needed for the `!vouch` prefix command.

### Bot permissions

Grant only the permissions needed by the features you intend to use. The bot may need:

- View Channels
- Send Messages
- Embed Links
- Attach Files
- Read Message History
- Manage Channels
- Manage Messages
- Manage Roles
- Moderate Members
- Kick Members
- Ban Members
- Mention Everyone (only if your announcement/status workflow needs it)

Discord role hierarchy still applies: the bot's role must be above roles it assigns or members it moderates.

## Configuration

The bot requires `DISCORD_TOKEN`. Other environment variables are optional.

The `.env.example` file is a reference template for the supported variables. **The bot does not load `.env` files automatically**, so set variables in your shell or hosting dashboard. Do not commit `.env`, `config.json`, or a real bot token.

| Variable | Required | Description |
|---|---:|---|
| `DISCORD_TOKEN` | Yes | Discord bot token. |
| `DATABASE_URL` | Recommended | PostgreSQL connection string for durable configuration storage (for example, Render PostgreSQL). |
| `DISCORD_GUILD_ID` | No | Sync slash commands to one server; omit to sync globally. |
| `PORT` | No | HTTP health-check port; defaults to `8080`. |
| `CONFIG_FILE` | No | Legacy/default config-file path; defaults to `config.json`. |
| `GUILD_CONFIG_FILE` | No | Local per-server settings file; defaults to `guild_config.json`.
| `PANEL_CHANNEL_ID` | No | Ticket panel channel ID. |
| `TICKET_CATEGORY_ID` | No | Category where ticket channels are created. |
| `VOUCH_CHANNEL_ID` | No | Customer vouch channel ID. |
| `STATUS_CHANNEL_ID` | No | Shop status channel ID. |
| `WELCOME_GOODBYE_CHANNEL_ID` | No | Welcome/goodbye channel ID. |
| `PROOF_CHANNEL_ID` | No | Proof submission channel ID. |
| `STAFF_ROLE_ID` | No | Staff role ID. |
| `CUSTOMER_ROLE_ID` | No | Customer role ID used by the join/role flow. |

The bot creates `config.json` automatically when it is missing. For durable configuration on Render (whose free service filesystem is ephemeral), attach a Render PostgreSQL database and set its internal connection string as `DATABASE_URL` in the bot service environment. The bot creates `bot_guild_config` automatically and stores settings separately for each Discord server. It restores all server settings on startup, retries temporary database failures, and persists shop-status cooldowns. Use `/dbstatus` to verify the connection and `/exportconfig` to download a per-server settings backup. The export is a manual settings backup; it does not contain order history, staff activity or appeals. Full database backups are handled separately by the GitHub Actions workflow. Existing single-server settings in the legacy `bot_config` record are migrated to the first server that loads them. You only need to configure `DATABASE_URL` once; after that, normal code redeployments and restarts keep your server setup. Without `DATABASE_URL`, configuration remains local and can be lost on a restart.

## Run locally

### Windows PowerShell

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
$env:DISCORD_TOKEN = "YOUR_BOT_TOKEN"
# Optional examples:
# $env:DISCORD_GUILD_ID = "YOUR_SERVER_ID"
# $env:STAFF_ROLE_ID = "YOUR_STAFF_ROLE_ID"
python bot.py
```

### Linux / macOS

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
export DISCORD_TOKEN="YOUR_BOT_TOKEN"
# Optional examples:
# export DISCORD_GUILD_ID="YOUR_SERVER_ID"
# export STAFF_ROLE_ID="YOUR_STAFF_ROLE_ID"
python bot.py
```

Set any additional environment variables the same way before starting the bot.

## First-time server setup

1. Invite the bot and enable the two privileged intents in the Developer Portal.
2. Start the bot and run `/setup` as a server Administrator. Select the ticket panel channel and ticket category; optionally select the staff role and vouch channel.
3. Run `/setupproof` to choose the proof submission channel.
4. Run `/setupstatus` to choose the shop status channel.
5. Run `/setupjoins` to choose the welcome/goodbye channel; optionally choose the customer role.
6. Give the bot the channel and role permissions required by the features you enabled, and place its role above roles it needs to assign or moderate.

Members can then use `/proof`, `/vouch`, `!vouch` and `/vouchcount`. Staff can use `/ticketpanel` to post another ticket panel when needed.

## Render deployment

1. Create a **Background Worker** (or another always-running Python service) from this repository.
2. Use `pip install -r requirements.txt` as the build command.
3. Use `python bot.py` as the start command.
4. Add `DISCORD_TOKEN` in the service's environment settings. Add the channel/role ID variables listed above if the host filesystem is ephemeral.
5. Optionally set `DISCORD_GUILD_ID` for quicker command synchronization during setup. Set `PORT` only if your service requires a specific web port; the default is `8080`.
6. If the platform supports an HTTP health check, use `/health` (which returns `OK`). The root route `/` returns the bot's online message.

Keep the service running continuously so the Discord bot stays connected.

## Security notes

- Never share or commit your Discord bot token. If it is exposed, reset it in the Discord Developer Portal immediately.
- Keep `.env` and `config.json` out of version control.
- Use a private staff role and review the bot's role hierarchy and permissions regularly.
- Do not grant Administrator to the bot unless you have a specific reason; grant the individual permissions required instead.


## Automated encrypted PostgreSQL backups

The workflow at .github/workflows/postgres-backup.yml runs daily and can also be started manually from GitHub Actions.

Add these two repository Actions secrets under Settings → Secrets and variables → Actions:

- DATABASE_URL: the Render PostgreSQL Internal Database URL (use the external URL only if GitHub-hosted runners cannot reach the internal host).
- BACKUP_ENCRYPTION_KEY: a long, unique random passphrase. Save it in a password manager; without it, encrypted backups cannot be restored.

Backups are encrypted with OpenSSL AES-256-CBC/PBKDF2 and uploaded as GitHub Actions artifacts for 14 days. Check the workflow run after adding the secrets. Download the artifact and decrypt/restore it only in a trusted environment. Example restore pipeline:

```bash
openssl enc -d -aes-256-cbc -pbkdf2 -in postgres-backup.sql.gz.enc -pass env:BACKUP_ENCRYPTION_KEY | gunzip | psql "$DATABASE_URL"
```

The workflow requires GitHub Actions to be enabled and the Render database to accept the runner's connection. The backup artifact is encrypted, but access to the repository and its Actions artifacts should still be restricted.

### New command notes

- Orders and appeals require DATABASE_URL and create their own PostgreSQL tables automatically.
- Order statuses are pending, processing, completed, and cancelled.
- Anti-spam deletes rapid/repeated messages and attempts a 45-second timeout. Staff are exempt.
- Join-raid detection alerts the configured mod-log channel after at least eight joins in 20 seconds. It deliberately does not mass-kick or ban members automatically.
- Appeal submissions are private to the submitting member; staff review results are sent by DM when the member accepts DMs.
