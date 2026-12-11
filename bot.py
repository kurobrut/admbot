"""ali's adm house bot (rewrite).

Changes vs. the old version:
- Proof blur / OCR / OpenCV / numpy removed. /proof now posts the image as-is
  (optionally with watermark.png centered on it, if that file exists).
- Slash-command sync fixed for DISCORD_GUILD_ID.
- Startup work moved to setup_hook.
- Staff role is no longer wiped by re-running /setup.
- Guild-only commands, safer ticket closing, native RoleSelect for /say,
  channel.purge for /clear, /ban works on users who already left.
"""

import asyncio
import io
import json
import logging
import os
import re
from datetime import timedelta
from threading import Thread

import discord
import psycopg
from psycopg.types.json import Jsonb
from discord import app_commands
from discord.ext import commands
from flask import Flask
from PIL import Image, ImageChops, ImageOps

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("alibot")


# =========================================================
# KEEP ALIVE
# =========================================================

app = Flask(__name__)


@app.route("/")
def home():
    return "ali's adm house bot is online! ♡"


@app.route("/health")
def health():
    return "OK"


def keep_alive():
    port = int(os.environ.get("PORT", 8080))

    def run():
        app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)

    Thread(target=run, daemon=True).start()
    log.info("Keep-alive web server started on port %s", port)


# =========================================================
# CONFIG
# =========================================================
# Source of truth is config.json. Environment variables are only used to fill
# in values that are missing, so they survive a wiped (ephemeral) filesystem,
# while /setup commands still work between restarts.

CONFIG_FILE = os.getenv("CONFIG_FILE", "config.json")
GUILD_CONFIG_FILE = os.getenv("GUILD_CONFIG_FILE", "guild_config.json")

CONFIG_ENV_KEYS = {
    "panel_channel_id": "PANEL_CHANNEL_ID",
    "ticket_category_id": "TICKET_CATEGORY_ID",
    "vouch_channel_id": "VOUCH_CHANNEL_ID",
    "status_channel_id": "STATUS_CHANNEL_ID",
    "welcome_goodbye_channel_id": "WELCOME_GOODBYE_CHANNEL_ID",
    "proof_channel_id": "PROOF_CHANNEL_ID",
    "staff_role_id": "STAFF_ROLE_ID",
    "customer_role_id": "CUSTOMER_ROLE_ID",
}


def env_int(name):
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return None
    try:
        return int(raw)
    except ValueError:
        log.warning("Ignoring invalid %s: %r", name, raw)
        return None


guild_configs = {}
legacy_config_claimed = False

def get_guild_config(guild_id):
    global legacy_config_claimed
    if guild_id is None:
        return config
    key = int(guild_id)
    if key not in guild_configs:
        legacy_guild_id = env_int("DISCORD_GUILD_ID")
        should_migrate_legacy = (
            not legacy_config_claimed
            and (legacy_guild_id is None or key == legacy_guild_id)
        )
        if should_migrate_legacy:
            # Migrate the old single-server config to its declared guild, or
            # to the first guild when no DISCORD_GUILD_ID was supplied.
            guild_configs[key] = dict(config)
            legacy_config_claimed = True
        else:
            # New guilds must not inherit another server's channel/role IDs.
            guild_configs[key] = {
                name: value for name, env_name in CONFIG_ENV_KEYS.items()
                if (value := env_int(env_name)) is not None
            }
    return guild_configs[key]


def save_config(data, guild_id=None):
    if guild_id is None:
        try:
            with open(CONFIG_FILE, "w", encoding="utf-8") as file:
                json.dump(data, file, indent=2)
        except OSError as error:
            log.warning("Could not save local config: %s", error)
        return
    guild_id = int(guild_id)
    guild_configs[guild_id] = data
    try:
        with open(GUILD_CONFIG_FILE, "w", encoding="utf-8") as file:
            json.dump({str(key): value for key, value in guild_configs.items()}, file, indent=2)
    except OSError as error:
        log.warning("Could not save local per-server config: %s", error)
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        log.warning("DATABASE_URL is not set; guild %s settings may not survive restart.", guild_id)
        return
    for attempt in range(1, 4):
        try:
            with psycopg.connect(database_url, connect_timeout=10) as connection:
                connection.execute("CREATE TABLE IF NOT EXISTS bot_guild_config (guild_id BIGINT PRIMARY KEY, data JSONB NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())")
                connection.execute("INSERT INTO bot_guild_config (guild_id,data) VALUES (%s,%s) ON CONFLICT (guild_id) DO UPDATE SET data=EXCLUDED.data, updated_at=NOW()", (guild_id, Jsonb(data)))
            return
        except Exception:
            log.exception("Could not save guild %s settings (attempt %s/3)", guild_id, attempt)
            if attempt < 3:
                import time
                time.sleep(attempt * 2)


def load_config_from_database():
    """Restore legacy defaults and all per-server configuration with retry."""
    global legacy_config_claimed
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        log.warning("DATABASE_URL is not set; server settings may be lost on restart.")
        return
    for attempt in range(1, 4):
        try:
            with psycopg.connect(database_url, connect_timeout=10) as connection:
                connection.execute("CREATE TABLE IF NOT EXISTS bot_config (config_id INTEGER PRIMARY KEY CHECK (config_id=1), data JSONB NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())")
                connection.execute("CREATE TABLE IF NOT EXISTS bot_guild_config (guild_id BIGINT PRIMARY KEY, data JSONB NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())")
                legacy = connection.execute("SELECT data FROM bot_config WHERE config_id=1").fetchone()
                if legacy and isinstance(legacy[0], dict):
                    config.update(legacy[0])
                rows = connection.execute("SELECT guild_id,data FROM bot_guild_config").fetchall()
                for guild_id, data in rows:
                    if isinstance(data, dict):
                        guild_configs[int(guild_id)] = data
                if guild_configs:
                    legacy_config_claimed = True
            log.info("Database ready; restored %d guild configuration(s).", len(guild_configs))
            return
        except Exception:
            log.exception("Database restore failed (attempt %s/3).", attempt)
            if attempt < 3:
                import time
                time.sleep(attempt * 2)


def load_guild_configs_local():
    global legacy_config_claimed
    if not os.path.exists(GUILD_CONFIG_FILE):
        return
    try:
        with open(GUILD_CONFIG_FILE, "r", encoding="utf-8") as file:
            loaded = json.load(file)
        if isinstance(loaded, dict):
            for guild_id, data in loaded.items():
                if str(guild_id).isdigit() and isinstance(data, dict):
                    guild_configs[int(guild_id)] = data
            if guild_configs:
                legacy_config_claimed = True
                log.info("Restored %d per-server configuration(s) from local storage.", len(guild_configs))
    except (OSError, json.JSONDecodeError):
        log.exception("Could not load local per-server configuration.")


def load_config():
    data = {}
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as file:
                loaded = json.load(file)
            if isinstance(loaded, dict):
                data = loaded
        except (json.JSONDecodeError, OSError) as error:
            log.warning("Could not read %s: %s", CONFIG_FILE, error)

    changed = False
    for key, env_name in CONFIG_ENV_KEYS.items():
        if data.get(key) is None:
            value = env_int(env_name)
            if value is not None:
                data[key] = value
                changed = True
        elif key not in data:
            data[key] = None
            changed = True
    # Bootstrap/update only the local file here. Do NOT call save_config(),
    # because it also writes to PostgreSQL. On ephemeral hosts, a missing local
    # config.json must never overwrite the durable database before it is loaded.
    if changed or not os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "w", encoding="utf-8") as file:
                json.dump(data, file, indent=2)
        except OSError as error:
            log.warning("Could not initialize local config %s: %s", CONFIG_FILE, error)
    return data


config = load_config()


def get_config_channel(guild, key, channel_type=discord.TextChannel):
    """Return the configured channel of the given type, or None."""
    channel_id = get_guild_config(guild.id).get(key)
    if not channel_id or guild is None:
        return None
    channel = guild.get_channel(int(channel_id))
    return channel if isinstance(channel, channel_type) else None


# =========================================================
# BOT
# =========================================================

TICKET_TOPIC_PREFIX = "ali_adm_ticket:"
VOUCH_TITLE = "୨୧・𝘯𝘦𝘸 𝘤𝘶𝘴𝘵𝘰𝘮𝘦𝘳 𝘷𝘰𝘶𝘤𝘩 ♡"

intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.message_content = True  # only needed for the !vouch prefix command


class AliBot(commands.Bot):
    async def setup_hook(self):
        await asyncio.to_thread(load_guild_configs_local)
        await asyncio.to_thread(load_config_from_database)
        self.add_view(TicketView())
        self.add_view(CloseTicketView())
        self.rename_task = asyncio.create_task(process_channel_renames())
        self.ticket_reminder_task = asyncio.create_task(process_ticket_reminders())
        self.ticket_inactivity_task = asyncio.create_task(process_ticket_inactivity())
        self.raid_alert_task = asyncio.create_task(process_raid_alerts())

        guild_id = os.getenv("DISCORD_GUILD_ID")
        try:
            if guild_id:
                guild = discord.Object(id=int(guild_id))
                # Commands are registered globally; copy them to the guild
                # first, otherwise a guild sync would register nothing.
                self.tree.copy_global_to(guild=guild)
                synced = await self.tree.sync(guild=guild)
                log.info("Synced %d commands to guild %s", len(synced), guild_id)
            else:
                synced = await self.tree.sync()
                log.info("Synced %d global commands", len(synced))
        except ValueError:
            log.warning("DISCORD_GUILD_ID is invalid; falling back to global sync.")
            synced = await self.tree.sync()
            log.info("Synced %d global commands", len(synced))
        except Exception:
            log.exception("Command sync failed")

    async def close(self):
        task = getattr(self, "rename_task", None)
        if task:
            task.cancel()
        reminder_task = getattr(self, "ticket_reminder_task", None)
        if reminder_task:
            reminder_task.cancel()
        inactivity_task = getattr(self, "ticket_inactivity_task", None)
        if inactivity_task:
            inactivity_task.cancel()
        raid_task = getattr(self, 'raid_alert_task', None)
        if raid_task:
            raid_task.cancel()
        await super().close()


bot = AliBot(command_prefix="!", intents=intents)


# =========================================================
# STYLE
# =========================================================

PINK = discord.Color.from_rgb(255, 143, 194)
GREEN = discord.Color.from_rgb(87, 242, 135)
RED = discord.Color.from_rgb(237, 66, 69)
GRAY = discord.Color.from_rgb(149, 165, 166)


def styled_embed(title, description, color=PINK):
    embed = discord.Embed(title=title, description=description, color=color)
    embed.set_footer(text="୨୧ ali's adm house • Customer Shop ♡")
    embed.timestamp = discord.utils.utcnow()
    return embed


# =========================================================
# PROOF WATERMARK (optional, no blur)
# =========================================================

WATERMARK_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "watermark.png"
)
MAX_PROOF_PIXELS = 40_000_000
_watermark_cache = None


def load_watermark():
    """Load watermark.png (black background made transparent). None if missing."""
    global _watermark_cache
    if _watermark_cache is not None:
        return _watermark_cache.copy()
    try:
        with Image.open(WATERMARK_PATH) as raw:
            watermark = raw.convert("RGBA")
    except (OSError, ValueError):
        return None

    r, g, b, _ = watermark.split()
    brightest = ImageChops.lighter(ImageChops.lighter(r, g), b)
    watermark.putalpha(brightest.point(lambda v: 255 if v >= 35 else 0))
    _watermark_cache = watermark
    return watermark.copy()


def process_proof(image_data: bytes):
    """Return PNG bytes with the watermark applied, or None if no watermark file."""
    watermark = load_watermark()
    if watermark is None:
        return None

    with Image.open(io.BytesIO(image_data)) as img:
        if img.width * img.height > MAX_PROOF_PIXELS:
            raise ValueError("Image has too many pixels.")
        base = ImageOps.exif_transpose(img).convert("RGBA")

    target_width = max(1, int(base.width * 0.30))
    scale = target_width / watermark.width
    watermark = watermark.resize(
        (target_width, max(1, int(watermark.height * scale))),
        Image.Resampling.LANCZOS,
    )
    position = (
        (base.width - watermark.width) // 2,
        (base.height - watermark.height) // 2,
    )
    base.alpha_composite(watermark, dest=position)

    output = io.BytesIO()
    base.convert("RGB").save(output, format="PNG", optimize=True)
    return output.getvalue()


# =========================================================
# HELPERS
# =========================================================

def get_staff_role_ids(guild_id=None):
    """Return unique configured staff role IDs, including the legacy single-role setting."""
    cfg = get_guild_config(guild_id)
    raw_ids = cfg.get("staff_role_ids") or []
    if not isinstance(raw_ids, list):
        raw_ids = [raw_ids]
    legacy_id = cfg.get("staff_role_id")
    if legacy_id:
        raw_ids.append(legacy_id)

    role_ids = []
    for raw_id in raw_ids:
        try:
            role_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        if role_id not in role_ids:
            role_ids.append(role_id)
    return role_ids


def is_staff(interaction: discord.Interaction):
    """Administrators, any configured staff role, or Manage Channels as fallback."""
    user = interaction.user
    if interaction.guild is None or not isinstance(user, discord.Member):
        return False
    if user.guild_permissions.administrator:
        return True
    staff_role_ids = get_staff_role_ids(interaction.guild.id)
    if staff_role_ids:
        member_role_ids = {role.id for role in user.roles}
        return any(role_id in member_role_ids for role_id in staff_role_ids)
    return user.guild_permissions.manage_channels


def missing_bot_permissions(channel, *permissions):
    """Return display names of permissions the bot lacks in a channel."""
    guild = getattr(channel, "guild", None)
    me = guild.me if guild else None
    if me is None:
        return [name for name, _ in permissions]
    perms = channel.permissions_for(me)
    return [name for name, attr in permissions if not getattr(perms, attr, False)]


def format_missing(missing, where):
    return "❌ I am missing " + ", ".join(f"**{x}**" for x in missing) + f" in {where}."


def member_hierarchy_error(interaction: discord.Interaction, target):
    """Check whether the staff member may moderate target. Non-members pass."""
    guild = interaction.guild
    actor = interaction.user
    if guild is None or not isinstance(actor, discord.Member):
        return "❌ This command can only be used in a server."
    if target.id == actor.id:
        return "❌ You cannot target yourself."
    if target.id == guild.owner_id:
        return "❌ You cannot moderate the server owner."
    if not isinstance(target, discord.Member):
        return None
    if actor.id != guild.owner_id and target.top_role >= actor.top_role:
        return "❌ You cannot target someone with an equal or higher role."
    me = guild.me
    if me is None:
        return "❌ I couldn't find my member role information."
    if target.top_role >= me.top_role:
        return "❌ I cannot target that user because their highest role is equal to or higher than mine."
    return None


async def safe_send(interaction, content=None, *, embed=None, ephemeral=False, view=None):
    """Respond or follow up without crashing on expired/unknown interactions."""
    kwargs = {"content": content, "embed": embed, "ephemeral": ephemeral}
    if view is not None:
        kwargs["view"] = view
    try:
        if interaction.response.is_done():
            return await interaction.followup.send(**kwargs)
        return await interaction.response.send_message(**kwargs)
    except (discord.NotFound, discord.HTTPException) as error:
        log.warning("Could not respond: %s: %s", type(error).__name__, error)
        return None


def clean_reason(reason: str):
    return reason.strip() or "No reason provided"


def esc(text: str):
    return discord.utils.escape_markdown(text)


async def post_vouch(guild, user, message):
    """Post a vouch embed. Returns an error string, or None on success."""
    message = message.strip()
    if not message:
        return "❌ Please enter a vouch message."
    if len(message) > 1000:
        return "❌ Your vouch is too long. Please keep it under **1000 characters**."

    channel = get_config_channel(guild, "vouch_channel_id")
    if channel is None:
        return "❌ The vouch channel hasn't been configured yet."

    missing = missing_bot_permissions(
        channel,
        ("View Channel", "view_channel"),
        ("Send Messages", "send_messages"),
        ("Embed Links", "embed_links"),
    )
    if missing:
        return format_missing(missing, "the vouch channel")

    embed = styled_embed(
        title=VOUCH_TITLE,
        description=(
            f"**{esc(message)}**\n\n"
            f"୨୧ **𝘤𝘶𝘴𝘵𝘰𝘮𝘦𝘳**\n{user.mention}\n\nThank you so much! ♡"
        ),
        color=PINK,
    )
    embed.set_author(name="୨୧ 𝘢𝘭𝘪'𝘴 𝘢𝘥𝘮 𝘩𝘰𝘶𝘴𝘦 ♡")
    try:
        await channel.send(
            content=user.mention,
            embed=embed,
            allowed_mentions=discord.AllowedMentions(users=[user]),
        )
    except discord.Forbidden:
        return "❌ I cannot post in the vouch channel. Check my channel permissions."
    except discord.HTTPException as error:
        log.error("Vouch HTTP error: %s", error)
        return "❌ Discord rejected the vouch. Please try again."
    return None


# =========================================================
# CHANNEL RENAME QUEUE
# =========================================================

pending_renames = {}


async def process_channel_renames():
    """Rename channels one at a time, respecting Discord's rate limits."""
    while True:
        try:
            if pending_renames:
                channel_id, new_name = next(iter(pending_renames.items()))
                del pending_renames[channel_id]
                channel = bot.get_channel(channel_id)
                if channel and channel.name != new_name:
                    try:
                        await channel.edit(name=new_name, reason="Shop status update")
                    except discord.Forbidden:
                        log.warning("Missing Manage Channels for %s", channel_id)
                    except discord.HTTPException as error:
                        if error.status == 429:
                            pending_renames[channel_id] = new_name
                            await asyncio.sleep(max(1, getattr(error, "retry_after", 5)))
                        else:
                            log.error("Rename HTTP error for %s: %s", channel_id, error)
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Rename worker error; continuing")
            await asyncio.sleep(5)


# =========================================================
# MEMBER JOIN / LEAVE
# =========================================================

@bot.event
async def on_member_join(member: discord.Member):
    guild = member.guild

    role_id = get_guild_config(guild.id).get("customer_role_id")
    if role_id:
        role = guild.get_role(int(role_id))
        me = guild.me
        if role is None:
            log.warning("Customer role %s not found.", role_id)
        elif me is None or not me.guild_permissions.manage_roles:
            log.warning("I need Manage Roles to give %s.", role.name)
        elif role >= me.top_role:
            log.warning("Cannot give %s: role is above the bot.", role.name)
        else:
            try:
                await member.add_roles(role, reason="Automatic customer role on join")
            except discord.HTTPException as error:
                log.error("Customer role assignment failed: %s", error)

    channel = get_config_channel(guild, "welcome_goodbye_channel_id")
    if channel is None:
        return

    embed = styled_embed(
        title="🌸 ୨୧ welcome to ali's adm house! ♡",
        description=(
            f"Welcome {member.mention}! We're so happy to have you here! ♡\n\n"
            "✦ **Getting Started**\n"
            "• Check out our products and shop listings.\n"
            "• Open a support ticket for custom orders or questions.\n"
            "• Feel free to chat and enjoy the community! ♡"
        ),
    )
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.add_field(name="🌸 Customer", value=member.mention, inline=False)
    embed.add_field(name="⭐ Members", value=f"`{guild.member_count}`", inline=False)
    embed.set_footer(text="୨୧ ali's adm house • Welcome ♡")
    try:
        await channel.send(
            content=f"👋 Welcome to the server {member.mention}! ♡",
            embed=embed,
            allowed_mentions=discord.AllowedMentions(users=[member]),
        )
    except discord.HTTPException as error:
        log.error("Welcome message failed: %s", error)


@bot.event
async def on_member_remove(member: discord.Member):
    channel = get_config_channel(member.guild, "welcome_goodbye_channel_id")
    if channel is None:
        return

    embed = styled_embed(
        title="💔 ୨୧ goodbye, see you soon! ♡",
        description=(
            f"**{esc(member.name)}** has left **ali's adm house**... 💔\n\n"
            "We're sad to see you leave, but we hope to see you back again soon! ♡"
        ),
        color=GRAY,
    )
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.add_field(name="👋 Member", value=f"`{member.name}`", inline=False)
    embed.set_footer(text="୨୧ ali's adm house • Goodbye ♡")
    try:
        await channel.send(embed=embed)
    except discord.HTTPException as error:
        log.error("Goodbye message failed: %s", error)


# =========================================================
# TICKETS
# =========================================================

def ticket_username(user: discord.abc.User):
    name = "".join(
        c if c.isalnum() or c == "-" else "-"
        for c in user.name.lower().replace("_", "-")
    ).strip("-")
    return name or str(user.id)


def ticket_owner_id(channel):
    """Read the owner ID from legacy and reminder-enabled ticket topics."""
    topic = channel.topic or ""
    if not topic.startswith(TICKET_TOPIC_PREFIX):
        return None
    try:
        return int(topic[len(TICKET_TOPIC_PREFIX):].split(":", 1)[0])
    except (TypeError, ValueError):
        return None


async def process_ticket_reminders():
    """Ping ticket owners every 3 hours while their vouch is missing or expired."""
    while True:
        try:
            now = discord.utils.utcnow()
            for guild in bot.guilds:
                vouch_channel = get_config_channel(guild, "vouch_channel_id")
                if vouch_channel is None:
                    continue
                for channel in guild.text_channels:
                    owner_id = ticket_owner_id(channel)
                    if owner_id is None:
                        continue
                    parts = (channel.topic or "")[len(TICKET_TOPIC_PREFIX):].split(":")
                    try:
                        opened_at = int(parts[1]) if len(parts) > 1 else int(channel.created_at.timestamp())
                        last_reminder = int(parts[2]) if len(parts) > 2 else 0
                    except (TypeError, ValueError):
                        opened_at = int(channel.created_at.timestamp())
                        last_reminder = 0
                    if now.timestamp() - max(opened_at, last_reminder) < 3 * 3600:
                        continue
                    member = guild.get_member(owner_id)
                    if member is None:
                        continue
                    cutoff = now - timedelta(hours=3)
                    has_recent_vouch = False
                    try:
                        async for message in vouch_channel.history(limit=500, after=cutoff):
                            if message.author == bot.user and member in message.mentions:
                                has_recent_vouch = True
                                break
                    except (discord.Forbidden, discord.HTTPException) as error:
                        log.warning("Could not check recent vouch for ticket %s: %s", channel.id, error)
                        continue
                    if has_recent_vouch:
                        continue
                    try:
                        await channel.send(
                            f"{member.mention} ♡ Just checking in! Have you left your vouch yet? "
                            f"Please use `/vouch` in the configured vouch channel before closing your ticket. "
                            f"Vouches are valid for **3 hours**.",
                            allowed_mentions=discord.AllowedMentions(users=[member]),
                        )
                        topic_parts = (channel.topic or "")[len(TICKET_TOPIC_PREFIX):].split(":")
                        while len(topic_parts) < 3:
                            topic_parts.append("0")
                        topic_parts[0] = str(owner_id)
                        topic_parts[1] = str(opened_at)
                        topic_parts[2] = str(int(now.timestamp()))
                        await channel.edit(
                            topic=TICKET_TOPIC_PREFIX + ":".join(topic_parts),
                            reason="Update ticket vouch reminder timestamp",
                        )
                    except discord.HTTPException as error:
                        log.warning("Could not send ticket reminder in %s: %s", channel.id, error)
            await asyncio.sleep(300)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Ticket reminder worker error")
            await asyncio.sleep(300)

async def process_ticket_inactivity():
    """Close tickets after 48 hours without a customer/staff message, exporting a transcript first."""
    while True:
        try:
            now = discord.utils.utcnow().timestamp()
            for guild in bot.guilds:
                for channel in list(guild.text_channels):
                    topic = channel.topic or ""
                    if not topic.startswith(TICKET_TOPIC_PREFIX):
                        continue
                    parts = topic[len(TICKET_TOPIC_PREFIX):].split(":")
                    try:
                        last_activity = int(parts[3]) if len(parts) > 3 else int(channel.created_at.timestamp())
                    except (TypeError, ValueError):
                        last_activity = int(channel.created_at.timestamp())
                    if now - last_activity < 48 * 3600:
                        continue
                    reason = "Automatically closed after 48 hours of inactivity."
                    await make_ticket_transcript(channel, reason)
                    await send_mod_log(guild, "Ticket auto-closed", f"#{channel.name} was closed after 48 hours without activity.", GRAY)
                    try:
                        await channel.delete(reason=reason)
                    except discord.HTTPException:
                        log.exception("Could not auto-close inactive ticket %s.", channel.id)
            await asyncio.sleep(900)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Ticket inactivity worker error.")
            await asyncio.sleep(900)

class TicketView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Open Ticket", emoji="🎫", style=discord.ButtonStyle.primary, custom_id="ali_adm_open_ticket")
    async def open_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.guild is None:
            return await safe_send(interaction, "❌ This button can only be used in a server.", ephemeral=True)
        await interaction.response.send_message("♡ Select what you need help with:", view=TicketCategoryView(), ephemeral=True)


class TicketCategoryView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=90)

    @discord.ui.select(placeholder="Choose a ticket category...", min_values=1, max_values=1, options=[
        discord.SelectOption(label="General Support", value="General Support", emoji="💬"),
        discord.SelectOption(label="Custom Order", value="Custom Order", emoji="🏡"),
        discord.SelectOption(label="Payment", value="Payment", emoji="💳"),
        discord.SelectOption(label="Technical Help", value="Technical Help", emoji="🛠️"),
        discord.SelectOption(label="Other", value="Other", emoji="📩"),
    ])
    async def choose_category(self, interaction: discord.Interaction, select: discord.ui.Select):
        await create_ticket_for_interaction(interaction, select.values[0])


async def create_ticket_for_interaction(interaction: discord.Interaction, ticket_type: str):
    guild = interaction.guild
    if guild is None:
        return await safe_send(interaction, "❌ This can only be used in a server.", ephemeral=True)
    category = get_config_channel(guild, "ticket_category_id", discord.CategoryChannel)
    if category is None:
        return await safe_send(interaction, "❌ The ticket category has not been configured.", ephemeral=True)
    me = guild.me
    if me is None:
        return await safe_send(interaction, "❌ I could not find my server member information.", ephemeral=True)
    perms = category.permissions_for(me)
    missing = [name for name, attr in (("View Channel", "view_channel"), ("Manage Channels", "manage_channels")) if not getattr(perms, attr, False)]
    if missing:
        return await safe_send(interaction, format_missing(missing, "the ticket category"), ephemeral=True)
    existing = discord.utils.find(lambda c: ticket_owner_id(c) == interaction.user.id, guild.text_channels)
    if existing:
        return await safe_send(interaction, f"❌ You already have an open ticket: {existing.mention}", ephemeral=True)
    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        me: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, manage_channels=True, embed_links=True, attach_files=True),
        interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, attach_files=True, embed_links=True),
    }
    for staff_role_id in get_staff_role_ids(guild.id):
        staff_role = guild.get_role(staff_role_id)
        if staff_role:
            overwrites[staff_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, manage_channels=True, attach_files=True, embed_links=True)
    await interaction.response.defer(ephemeral=True)
    now = int(discord.utils.utcnow().timestamp())
    try:
        ticket_channel = await guild.create_text_channel(
            name=f"ticket-{ticket_type.lower().replace(' ', '-')}-{ticket_username(interaction.user)}"[:90],
            category=category,
            overwrites=overwrites,
            topic=f"{TICKET_TOPIC_PREFIX}{interaction.user.id}:{now}:0:{now}:type={ticket_type}",
            reason=f"{ticket_type} ticket opened by {interaction.user}",
        )
        embed = styled_embed("୨୧・𝘴𝘶𝘱𝘱𝘰𝘳𝘵 𝘵𝘪𝘤𝘬𝘦𝘵𝘴 ♡", f"Welcome {interaction.user.mention}! ♡\n\nThank you for contacting ali's adm house!\n\n**Category:** {ticket_type}\n\nPlease tell us what you need help with.\n\n୨୧ **House:**\n୨୧ **Build type:**\n\nA staff member will be with you shortly. ♡")
        await ticket_channel.send(content=interaction.user.mention, embed=embed, view=CloseTicketView(), allowed_mentions=discord.AllowedMentions(users=[interaction.user]))
        await interaction.followup.send(f"🎫 Your {ticket_type.lower()} ticket has been created: {ticket_channel.mention}", ephemeral=True)
        await send_mod_log(guild, "Ticket opened", f"Category: **{ticket_type}**\n{ticket_channel.mention} opened by {interaction.user.mention}.", GREEN)
    except discord.Forbidden:
        await interaction.followup.send("❌ Discord denied ticket creation. Check **Manage Channels**, **View Channel**, and role hierarchy.", ephemeral=True)
    except discord.HTTPException as error:
        log.error("Ticket create HTTP error: %s", error)
        await interaction.followup.send("❌ Discord returned an error while creating the ticket.", ephemeral=True)

async def make_ticket_transcript(channel, reason):
    log_channel = get_config_channel(channel.guild, "mod_log_channel_id")
    if log_channel is None:
        return
    try:
        rows = [f"Ticket: #{channel.name}", f"Guild: {channel.guild.name} ({channel.guild.id})", f"Close reason: {reason}", ""]
        async for msg in channel.history(limit=1000, oldest_first=True):
            stamp = msg.created_at.strftime("%Y-%m-%d %H:%M:%S UTC")
            body = (msg.content or "").replace("\n", " ")
            files = " ".join(item.url for item in msg.attachments)
            rows.append(f"[{stamp}] {msg.author} ({msg.author.id}): {body} {files}".strip())
        payload = "\n".join(rows).encode("utf-8", errors="replace")
        upload = discord.File(io.BytesIO(payload), filename=f"{channel.name}-transcript.txt")
        await send_mod_log(channel.guild, "Ticket transcript", f"Transcript for **#{channel.name}**. {reason}", GRAY, upload)
    except (discord.Forbidden, discord.HTTPException):
        log.exception("Could not export transcript for ticket %s.", channel.id)

class CloseTicketView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Claim Ticket", emoji="🙋", style=discord.ButtonStyle.primary, custom_id="ali_adm_claim_ticket")
    async def claim_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel = interaction.channel
        if not isinstance(channel, discord.TextChannel) or not (channel.topic or "").startswith(TICKET_TOPIC_PREFIX):
            return await safe_send(interaction, "❌ This is not an active ticket.", ephemeral=True)
        if not is_staff(interaction):
            return await safe_send(interaction, "❌ Only staff can claim tickets.", ephemeral=True)
        parts = (channel.topic or "").split(":")
        if any(part.startswith("claimed_by=") for part in parts):
            return await safe_send(interaction, "❌ This ticket has already been claimed.", ephemeral=True)
        parts.append("claimed_by=" + str(interaction.user.id))
        try:
            await channel.edit(topic=":".join(parts), reason="Ticket claimed")
            await interaction.response.send_message(f"🙋 {interaction.user.mention} claimed this ticket.")
            await send_mod_log(interaction.guild, "Ticket claimed", f"{channel.mention} claimed by {interaction.user.mention}.", GREEN)
        except discord.HTTPException:
            await safe_send(interaction, "❌ I could not claim this ticket.", ephemeral=True)

    @discord.ui.button(
        label="Close Ticket",
        emoji="🔒",
        style=discord.ButtonStyle.danger,
        custom_id="ali_adm_close_ticket",
    )
    async def close_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel = interaction.channel
        guild = interaction.guild
        if guild is None or not isinstance(channel, discord.TextChannel):
            return await safe_send(interaction, "❌ This ticket is no longer available.", ephemeral=True)

        # Never delete anything that isn't a ticket channel.
        if not (channel.topic or "").startswith(TICKET_TOPIC_PREFIX):
            return await safe_send(interaction, "❌ This isn't a ticket channel.", ephemeral=True)

        staff = is_staff(interaction)
        if staff:
            return await self._close(interaction, channel, f"Ticket closed by staff {interaction.user}",
                                     "🔒 Closing ticket in **3 seconds**...")

        if ticket_owner_id(channel) != interaction.user.id:
            return await safe_send(interaction, "❌ Only the ticket owner or staff can close this ticket.", ephemeral=True)

        vouch_channel = get_config_channel(guild, "vouch_channel_id")
        if vouch_channel is None:
            return await safe_send(interaction, "❌ The vouch channel has not been configured yet.", ephemeral=True)

        has_vouched = False
        cutoff = discord.utils.utcnow() - timedelta(hours=3)
        try:
            async for message in vouch_channel.history(limit=500, after=cutoff):
                if message.author == bot.user and interaction.user in message.mentions:
                    has_vouched = True
                    break
        except discord.Forbidden:
            return await safe_send(interaction, "❌ I cannot check the vouch channel. Please contact staff.", ephemeral=True)
        except discord.HTTPException as error:
            log.error("Vouch check HTTP error: %s", error)
            return await safe_send(interaction, "❌ I couldn't verify your vouch right now. Please try again.", ephemeral=True)

        if not has_vouched:
            commands_channel = discord.utils.get(guild.text_channels, name="₊˚⊹♡-𝓫𝓸𝓽-𝓬𝓸𝓶𝓶𝓪𝓷𝓭𝓼")
            mention = commands_channel.mention if commands_channel else "the bot commands channel"
            return await safe_send(
                interaction,
                f"Did you vouch yet? ♡\n\nPlease use `/vouch` in {mention} before closing your ticket!",
                ephemeral=True,
            )

        await self._close(
            interaction, channel, f"Ticket closed by customer {interaction.user}",
            "Thank you so much for your order and for leaving a vouch! ♡\n"
            "We hope to see you again at **ali's adm house**! 🌸\n\n"
            "🔒 *Closing this ticket in 3 seconds...*",
        )

    @staticmethod
    async def _close(interaction, channel, reason, message):
        try:
            await interaction.response.send_message(message)
            await make_ticket_transcript(channel, reason)
            await asyncio.sleep(3)
            await channel.delete(reason=reason)
        except discord.NotFound:
            pass
        except discord.Forbidden:
            await safe_send(interaction, "❌ I cannot delete this ticket channel. Check **Manage Channels**.", ephemeral=True)
        except discord.HTTPException as error:
            log.error("Ticket close HTTP error: %s", error)
            await safe_send(interaction, "❌ Discord rejected the ticket deletion.", ephemeral=True)


async def send_mod_log(guild, title, description, color=GRAY, file=None):
    channel = get_config_channel(guild, "mod_log_channel_id")
    if channel is None:
        return False
    try:
        embed = discord.Embed(title=title, description=description[:4000], color=color)
        embed.timestamp = discord.utils.utcnow()
        embed.set_footer(text="Miau Cat • Moderation Log")
        await channel.send(embed=embed, file=file)
        return True
    except (discord.Forbidden, discord.HTTPException):
        log.exception("Could not send mod log for guild %s.", guild.id)
        return False


def check_database_connection():
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        return False, "DATABASE_URL is not configured."
    with psycopg.connect(database_url, connect_timeout=8) as connection:
        count = connection.execute("SELECT COUNT(*) FROM bot_guild_config").fetchone()[0]
    return True, f"PostgreSQL connected; {count} server configuration(s) stored."


@bot.tree.command(name="dbstatus", description="Check PostgreSQL connection and saved server configurations.")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def dbstatus(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        return await safe_send(interaction, "❌ Administrator permission is required.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    try:
        ok, detail = await asyncio.to_thread(check_database_connection)
        await interaction.followup.send(("✅ " if ok else "⚠️ ") + detail, ephemeral=True)
    except Exception as error:
        log.exception("Database status check failed.")
        await interaction.followup.send(f"❌ PostgreSQL check failed: {type(error).__name__}. Check Render logs and DATABASE_URL.", ephemeral=True)


@bot.tree.command(name="exportconfig", description="Download a private backup of this server configuration.")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def exportconfig(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        return await safe_send(interaction, "❌ Administrator permission is required.", ephemeral=True)
    snapshot = json.dumps(get_guild_config(interaction.guild.id), indent=2, ensure_ascii=False).encode("utf-8")
    file = discord.File(io.BytesIO(snapshot), filename=f"guild-{interaction.guild.id}-config-backup.json")
    await interaction.response.send_message("🔐 Private configuration backup. Store this file securely.", file=file, ephemeral=True)

@bot.tree.command(name="importconfig", description="Restore this server's settings from an /exportconfig JSON backup.")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def importconfig(interaction: discord.Interaction, backup: discord.Attachment):
    if not interaction.user.guild_permissions.administrator:
        return await safe_send(interaction, "❌ Administrator permission is required.", ephemeral=True)
    if not backup.filename.lower().endswith(".json") or backup.size > 1024 * 1024:
        return await safe_send(interaction, "❌ Upload a JSON backup no larger than 1 MB.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    try:
        raw = await backup.read()
        restored = json.loads(raw.decode("utf-8"))
        if not isinstance(restored, dict) or not restored:
            raise ValueError("The backup must contain a non-empty JSON object.")
        if any(not isinstance(key, str) for key in restored):
            raise ValueError("Invalid configuration keys.")
        # Only accept the flat dictionary format produced by /exportconfig.
        if any(isinstance(value, (dict, list)) for value in restored.values()):
            raise ValueError("Unexpected nested configuration data.")
        await asyncio.to_thread(save_config, restored, interaction.guild.id)
        await interaction.followup.send(
            f"✅ Restored **{len(restored)}** configuration entries for **{esc(interaction.guild.name)}**. "
            "Restart the bot only if a feature does not pick up its settings immediately.",
            ephemeral=True,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        await interaction.followup.send(f"❌ This backup could not be imported: {esc(str(error))}", ephemeral=True)
    except Exception as error:
        log.exception("Configuration import failed for guild %s.", interaction.guild.id)
        await interaction.followup.send(f"❌ Import failed ({type(error).__name__}). Check the Render logs and database connection.", ephemeral=True)

@bot.tree.command(name="setupmodlog", description="Set the moderation and ticket log channel.")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def setupmodlog(interaction: discord.Interaction, channel: discord.TextChannel):
    if not interaction.user.guild_permissions.administrator:
        return await safe_send(interaction, "❌ Administrator permission is required.", ephemeral=True)
    missing = missing_bot_permissions(channel, ("View Channel", "view_channel"), ("Send Messages", "send_messages"), ("Embed Links", "embed_links"), ("Attach Files", "attach_files"))
    if missing:
        return await safe_send(interaction, format_missing(missing, "the log channel"), ephemeral=True)
    cfg = get_guild_config(interaction.guild.id)
    cfg["mod_log_channel_id"] = channel.id
    await asyncio.to_thread(save_config, cfg, interaction.guild.id)
    await safe_send(interaction, f"✅ Mod logs will be sent to {channel.mention}.", ephemeral=True)
    await send_mod_log(interaction.guild, "Mod log configured", f"Configured by {interaction.user.mention}.", GREEN)


@bot.tree.command(name="testhoneypot", description="Check honeypot permissions without kicking anyone.")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def testhoneypot(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        return await safe_send(interaction, "❌ Administrator permission is required.", ephemeral=True)
    channel = get_config_channel(interaction.guild, "honeypot_channel_id")
    if channel is None:
        return await safe_send(interaction, "❌ Honeypot is not configured. Run /setuphoneypot first.", ephemeral=True)
    missing = missing_bot_permissions(channel, ("View Channel", "view_channel"), ("Send Messages", "send_messages"), ("Embed Links", "embed_links"), ("Read Message History", "read_message_history"), ("Manage Messages", "manage_messages"))
    if interaction.guild.me is None or not interaction.guild.me.guild_permissions.kick_members:
        missing.append("Kick Members")
    result = "✅ Honeypot permissions look good." if not missing else "❌ Missing: " + ", ".join(missing)
    await safe_send(interaction, result + f"\nChannel: {channel.mention}\nNo one was kicked.", ephemeral=True)

# =========================================================
# SETUP COMMANDS (administrator only)
# =========================================================

@bot.tree.command(name="setup", description="Configure the ticket system.")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(
    panel_channel="Channel for the ticket panel",
    ticket_category="Category where tickets are created",
    staff_role="First staff role (optional)",
    staff_role_2="Second staff role (optional)",
    staff_role_3="Third staff role (optional)",
    staff_role_4="Fourth staff role (optional)",
    staff_role_5="Fifth staff role (optional)",
    vouch_channel="Vouch channel (leave empty to keep the current one)",
)
async def setup(
    interaction: discord.Interaction,
    panel_channel: discord.TextChannel,
    ticket_category: discord.CategoryChannel,
    staff_role: discord.Role | None = None,
    staff_role_2: discord.Role | None = None,
    staff_role_3: discord.Role | None = None,
    staff_role_4: discord.Role | None = None,
    staff_role_5: discord.Role | None = None,
    vouch_channel: discord.TextChannel | None = None,
):
    guild = interaction.guild
    if not interaction.user.guild_permissions.administrator:
        return await safe_send(interaction, "❌ You need **Administrator** permission.", ephemeral=True)
    me = guild.me
    if me is None:
        return await safe_send(interaction, "❌ I couldn't find my server member information.", ephemeral=True)

    missing = missing_bot_permissions(
        panel_channel,
        ("View Channel", "view_channel"),
        ("Send Messages", "send_messages"),
        ("Embed Links", "embed_links"),
    )
    if missing:
        return await safe_send(interaction, format_missing(missing, "the panel channel"), ephemeral=True)

    perms = ticket_category.permissions_for(me)
    if not perms.view_channel or not perms.manage_channels:
        return await safe_send(interaction, "❌ I need **View Channel** and **Manage Channels** for the ticket category.", ephemeral=True)

    selected_staff_roles = [
        role for role in (staff_role, staff_role_2, staff_role_3, staff_role_4, staff_role_5)
        if role is not None
    ]
    for role in selected_staff_roles:
        if role.is_default() or role.managed or role >= me.top_role:
            return await safe_send(
                interaction,
                f"❌ I cannot use {role.mention} because it is managed or too high for my role.",
                ephemeral=True,
            )

    cfg = get_guild_config(guild.id)
    cfg["panel_channel_id"] = panel_channel.id
    cfg["ticket_category_id"] = ticket_category.id
    if selected_staff_roles:
        role_ids = list(dict.fromkeys(role.id for role in selected_staff_roles))
        cfg["staff_role_ids"] = role_ids
        cfg["staff_role_id"] = role_ids[0]  # legacy compatibility
    if vouch_channel is not None:
        cfg["vouch_channel_id"] = vouch_channel.id
    await asyncio.to_thread(save_config, cfg, guild.id)

    embed = styled_embed(
        title="୨୧・𝘴𝘶𝘱𝘱𝘰𝘳𝘵 𝘵𝘪𝘤𝘬𝘦𝘵𝘴 ♡",
        description=(
            "Need help with an order?\nWant to ask about one of our houses?\n\n"
            "Click **🎫 Open Ticket** below to create a private ticket with our staff! ♡"
        ),
    )
    try:
        await panel_channel.send(embed=embed, view=TicketView())
        await safe_send(interaction, "♡ Ticket system configured successfully!", ephemeral=True)
    except discord.HTTPException as error:
        log.error("Setup panel error: %s", error)
        await safe_send(interaction, "❌ Configuration was saved, but I couldn't send the ticket panel. Check my permissions.", ephemeral=True)


@bot.tree.command(name="addstaffrole", description="Add another role to the ticket staff team.")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(role="The role to add to the staff team")
async def addstaffrole(interaction: discord.Interaction, role: discord.Role):
    if not interaction.user.guild_permissions.administrator:
        return await safe_send(interaction, "❌ You need **Administrator** permission.", ephemeral=True)

    me = interaction.guild.me
    if me is None:
        return await safe_send(interaction, "❌ I couldn't find my server member information.", ephemeral=True)
    if role.is_default() or role.managed or role >= me.top_role:
        return await safe_send(interaction, "❌ I cannot use that staff role because it is managed or too high for my role.", ephemeral=True)

    role_ids = get_staff_role_ids(interaction.guild.id)
    if role.id in role_ids:
        return await safe_send(interaction, f"♡ {role.mention} is already a staff role.", ephemeral=True)

    role_ids.append(role.id)
    cfg = get_guild_config(interaction.guild.id)
    cfg["staff_role_ids"] = role_ids
    cfg["staff_role_id"] = role.id  # legacy compatibility
    await asyncio.to_thread(save_config, cfg, interaction.guild.id)
    await safe_send(interaction, f"♡ Added {role.mention} to the staff team. It can access new tickets now.", ephemeral=True)


@bot.tree.command(name="removestaffrole", description="Remove a role from the ticket staff team.")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(role="The staff role to remove")
async def removestaffrole(interaction: discord.Interaction, role: discord.Role):
    if not interaction.user.guild_permissions.administrator:
        return await safe_send(interaction, "❌ You need **Administrator** permission.", ephemeral=True)

    role_ids = get_staff_role_ids()
    if role.id not in role_ids:
        return await safe_send(interaction, f"❌ {role.mention} is not in the staff team.", ephemeral=True)

    role_ids.remove(role.id)
    cfg = get_guild_config(interaction.guild.id)
    cfg["staff_role_ids"] = role_ids
    cfg["staff_role_id"] = role_ids[0] if role_ids else None
    await asyncio.to_thread(save_config, cfg, interaction.guild.id)
    await safe_send(interaction, f"♡ Removed {role.mention} from the staff team. Existing ticket permissions are unchanged; new tickets will use the updated staff list.", ephemeral=True)


@bot.tree.command(name="setuphoneypot", description="Post the honeypot warning panel.")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def setuphoneypot(
    interaction: discord.Interaction,
    channel: discord.TextChannel,
    bypass_role_1: discord.Role | None = None,
    bypass_role_2: discord.Role | None = None,
    bypass_role_3: discord.Role | None = None,
    bypass_role_4: discord.Role | None = None,
    bypass_role_5: discord.Role | None = None,
    bypass_role_6: discord.Role | None = None,
    bypass_role_7: discord.Role | None = None,
    bypass_role_8: discord.Role | None = None,
    bypass_role_9: discord.Role | None = None,
    bypass_role_10: discord.Role | None = None,
):
    if not interaction.user.guild_permissions.administrator:
        return await safe_send(interaction, "❌ You need **Administrator** permission.", ephemeral=True)

    missing = missing_bot_permissions(
        channel,
        ("View Channel", "view_channel"),
        ("Send Messages", "send_messages"),
        ("Embed Links", "embed_links"),
        ("Read Message History", "read_message_history"),
        ("Manage Messages", "manage_messages"),
    )
    if missing:
        return await safe_send(interaction, format_missing(missing, "that channel"), ephemeral=True)

    me = interaction.guild.me
    if me is None or not me.guild_permissions.kick_members:
        return await safe_send(interaction, "❌ I need the **Kick Members** server permission to run the honeypot.", ephemeral=True)

    bypass_roles = [
        role for role in (
            bypass_role_1, bypass_role_2, bypass_role_3, bypass_role_4, bypass_role_5,
            bypass_role_6, bypass_role_7, bypass_role_8, bypass_role_9, bypass_role_10,
        ) if role is not None
    ]
    # Deduplicate role IDs while preserving the selected order.
    bypass_roles = list({role.id: role for role in bypass_roles}.values())
    cfg = get_guild_config(interaction.guild.id)
    cfg["honeypot_channel_id"] = channel.id
    cfg["honeypot_bypass_role_ids"] = [role.id for role in bypass_roles]
    cfg["honeypot_kicks"] = 0
    cfg["honeypot_panel_message_id"] = None
    await asyncio.to_thread(save_config, cfg, interaction.guild.id)

    embed = discord.Embed(
        title="🚫 DO NOT SEND MESSAGES IN THIS CHANNEL",
        description="This channel is protected. Messages sent here may result in automatic removal.",
        color=RED,
    )
    embed.add_field(name="🪣 Kicks", value="**0**", inline=False)
    embed.set_footer(text="Miau Cat protection")
    embed.timestamp = discord.utils.utcnow()
    panel = await channel.send(embed=embed)
    cfg["honeypot_panel_message_id"] = panel.id
    await asyncio.to_thread(save_config, cfg, interaction.guild.id)
    await safe_send(interaction, f"♡ Honeypot panel posted in {channel.mention}.", ephemeral=True)

@bot.tree.command(name="setupstatus", description="Configure the shop status channel.")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def setupstatus(interaction: discord.Interaction, status_channel: discord.TextChannel):
    if not interaction.user.guild_permissions.administrator:
        return await safe_send(interaction, "❌ You need **Administrator** permission.", ephemeral=True)

    missing = missing_bot_permissions(
        status_channel,
        ("View Channel", "view_channel"),
        ("Send Messages", "send_messages"),
        ("Manage Channels", "manage_channels"),
    )
    if missing:
        return await safe_send(interaction, format_missing(missing, "that channel"), ephemeral=True)

    cfg = get_guild_config(interaction.guild.id)
    cfg["status_channel_id"] = status_channel.id
    await asyncio.to_thread(save_config, cfg, interaction.guild.id)
    await safe_send(interaction, f"♡ Status channel set to {status_channel.mention}.", ephemeral=True)


@bot.tree.command(name="setupjoins", description="Configure welcome/goodbye messages.")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def setupjoins(
    interaction: discord.Interaction,
    welcome_goodbye_channel: discord.TextChannel,
    customer_role: discord.Role | None = None,
):
    if not interaction.user.guild_permissions.administrator:
        return await safe_send(interaction, "❌ You need **Administrator** permission.", ephemeral=True)

    cfg = get_guild_config(interaction.guild.id)
    if customer_role:
        me = interaction.guild.me
        if me is None or customer_role.is_default() or customer_role.managed or customer_role >= me.top_role:
            return await safe_send(interaction, "❌ I cannot automatically give that customer role because it is managed or too high for my role.", ephemeral=True)
        cfg["customer_role_id"] = customer_role.id
    cfg["welcome_goodbye_channel_id"] = welcome_goodbye_channel.id
    await asyncio.to_thread(save_config, cfg, interaction.guild.id)
    await safe_send(interaction, "♡ Welcome/goodbye system configured!", ephemeral=True)


@bot.tree.command(name="setupproof", description="Configure the proof submission channel.")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def setupproof(interaction: discord.Interaction, proof_channel: discord.TextChannel):
    if not interaction.user.guild_permissions.administrator:
        return await safe_send(interaction, "❌ You need **Administrator** permission.", ephemeral=True)

    missing = missing_bot_permissions(
        proof_channel,
        ("View Channel", "view_channel"),
        ("Send Messages", "send_messages"),
        ("Attach Files", "attach_files"),
    )
    if missing:
        return await safe_send(interaction, format_missing(missing, "the proof channel"), ephemeral=True)

    cfg = get_guild_config(interaction.guild.id)
    cfg["proof_channel_id"] = proof_channel.id
    await asyncio.to_thread(save_config, cfg, interaction.guild.id)
    await safe_send(
        interaction,
        f"♡ Proof channel configured successfully!\n\n📸 Proof Channel: {proof_channel.mention}",
        ephemeral=True,
    )


# =========================================================
# GENERAL COMMANDS
# =========================================================

@bot.tree.command(name="ticketpanel", description="Send a ticket panel.")
@app_commands.guild_only()
async def ticketpanel(interaction: discord.Interaction, channel: discord.TextChannel):
    if not is_staff(interaction):
        return await safe_send(interaction, "❌ You need staff permissions.", ephemeral=True)

    missing = missing_bot_permissions(
        channel,
        ("View Channel", "view_channel"),
        ("Send Messages", "send_messages"),
        ("Embed Links", "embed_links"),
    )
    if missing:
        return await safe_send(interaction, format_missing(missing, "that channel"), ephemeral=True)

    embed = styled_embed(
        title="୨୧・𝘴𝘶𝘱𝘱𝘰𝘳𝘵 𝘵𝘪𝘤𝘬𝘦𝘵𝘴 ♡",
        description="Need help? ♡\n\nClick **🎫 Open Ticket** below to create a private ticket.",
    )
    try:
        await channel.send(embed=embed, view=TicketView())
        await safe_send(interaction, f"♡ Ticket panel sent to {channel.mention}.", ephemeral=True)
    except discord.HTTPException as error:
        log.error("Ticket panel error: %s", error)
        await safe_send(interaction, "❌ Discord rejected the ticket panel.", ephemeral=True)


@bot.tree.command(name="ping", description="Check the bot latency.")
async def ping(interaction: discord.Interaction):
    latency = round(bot.latency * 1000)
    await safe_send(interaction, f"♡ Pong!\n🌸 Latency: **{latency}ms**", ephemeral=True)


# =========================================================
# PROOF (no blur: image is posted as submitted, plus optional watermark)
# =========================================================

@bot.tree.command(name="proof", description="Upload a proof image.")
@app_commands.guild_only()
@app_commands.checks.cooldown(1, 30.0, key=lambda i: (i.guild_id, i.user.id))
@app_commands.describe(image="Proof image")
async def proof(interaction: discord.Interaction, image: discord.Attachment):
    guild = interaction.guild
    proof_channel = get_config_channel(guild, "proof_channel_id")
    if proof_channel is None:
        return await safe_send(interaction, "❌ Proof channel is not configured.", ephemeral=True)

    valid_extensions = (".png", ".jpg", ".jpeg", ".webp")
    content_type = (image.content_type or "").lower()
    if not (content_type.startswith("image/") or image.filename.lower().endswith(valid_extensions)):
        return await safe_send(interaction, "❌ Please upload a PNG, JPG, JPEG, or WEBP image.", ephemeral=True)
    if image.size > 10 * 1024 * 1024:
        return await safe_send(interaction, "❌ Please keep proof images under **10 MB**.", ephemeral=True)

    missing = missing_bot_permissions(
        proof_channel,
        ("View Channel", "view_channel"),
        ("Send Messages", "send_messages"),
        ("Attach Files", "attach_files"),
    )
    if missing:
        return await safe_send(interaction, format_missing(missing, "the proof channel"), ephemeral=True)

    await interaction.response.defer(ephemeral=True)
    try:
        image_data = await image.read()
        processed = await asyncio.to_thread(process_proof, image_data)
        if processed is None:
            # No watermark.png: validate it's a real image, then post unchanged.
            with Image.open(io.BytesIO(image_data)) as check:
                check.verify()
            file = discord.File(io.BytesIO(image_data), filename=image.filename)
        else:
            file = discord.File(io.BytesIO(processed), filename="proof.png")

        await proof_channel.send(content="♡ **New Proof!**\nThank you so much! ♡", file=file)
        await interaction.followup.send("♡ Your proof has been submitted!", ephemeral=True)
    except (OSError, ValueError, Image.DecompressionBombError):
        await interaction.followup.send("❌ That image could not be read. Please upload a valid PNG/JPG/WEBP image.", ephemeral=True)
    except discord.Forbidden:
        await interaction.followup.send("❌ I cannot post the proof. Check **Send Messages** and **Attach Files**.", ephemeral=True)
    except discord.HTTPException as error:
        log.error("Proof upload HTTP error: %s", error)
        await interaction.followup.send("❌ Discord rejected the proof upload. Please try again.", ephemeral=True)


# =========================================================
# VOUCHES
# =========================================================

@bot.tree.command(name="vouch", description="Leave a vouch.")
@app_commands.guild_only()
@app_commands.describe(message="Your vouch message")
async def vouch(interaction: discord.Interaction, message: str):
    error = await post_vouch(interaction.guild, interaction.user, message)
    if error:
        return await safe_send(interaction, error, ephemeral=True)
    await safe_send(interaction, "♡ Your vouch has been posted! Thank you! ⭐", ephemeral=True)


@bot.command(name="vouch")
@commands.guild_only()
async def vouch_prefix(ctx: commands.Context, *, message: str = None):
    if not message or not message.strip():
        return await ctx.send(
            "❌ Please include a vouch message!\n\nExample:\n`!vouch Great service! ♡`",
            delete_after=10,
        )
    error = await post_vouch(ctx.guild, ctx.author, message)
    if error:
        return await ctx.send(error, delete_after=10)
    try:
        await ctx.message.delete()
    except discord.HTTPException:
        pass
    await ctx.send(f"♡ Thank you {ctx.author.mention}, your vouch has been posted! ⭐", delete_after=5)


@bot.tree.command(name="vouchcount", description="Check the total number of vouches.")
@app_commands.guild_only()
async def vouchcount(interaction: discord.Interaction):
    channel = get_config_channel(interaction.guild, "vouch_channel_id")
    if channel is None:
        return await safe_send(interaction, "❌ Vouch channel isn't configured.", ephemeral=True)

    missing = missing_bot_permissions(
        channel,
        ("View Channel", "view_channel"),
        ("Read Message History", "read_message_history"),
    )
    if missing:
        return await safe_send(interaction, format_missing(missing, "the vouch channel"), ephemeral=True)

    await interaction.response.defer(ephemeral=True)
    count = 0
    try:
        async for msg in channel.history(limit=5000):
            if msg.author == bot.user and any(e.title == VOUCH_TITLE for e in msg.embeds):
                count += 1
        await interaction.followup.send(f"♡ **ali's adm house** has **{count}** vouch(es)! ⭐", ephemeral=True)
    except discord.Forbidden:
        await interaction.followup.send("❌ I cannot read the vouch channel history.", ephemeral=True)
    except discord.HTTPException as error:
        log.error("Vouch count HTTP error: %s", error)
        await interaction.followup.send("❌ Discord rejected the history request. Please try again.", ephemeral=True)


# =========================================================
# STATUS
# =========================================================

STATUS_COOLDOWN_SECONDS = 60
STATUS_LAST_CHANGED = {}  # guild_id -> event-loop monotonic timestamp

STATES = {
    "available": ("🟢・𝘰𝘳𝘥𝘦𝘳𝘴 𝘢𝘳𝘦 𝘢𝘷𝘢𝘪𝘭𝘢𝘣𝘭𝘦", "Our shop is currently **OPEN** for new orders! ♡", GREEN, "🟢-available"),
    "busy": ("🔴・𝘰𝘳𝘥𝘦𝘳𝘴 𝘢𝘳𝘦 𝘣𝘶𝘴𝘺", "Our shop is currently **BUSY**! ♡\nOrders may take a little longer.", RED, "🔴-busy"),
    "closed": ("⚪・𝘰𝘳𝘥𝘦𝘳𝘴 𝘢𝘳𝘦 𝘤𝘭𝘰𝘴𝘦𝘥", "Our shop is currently **CLOSED**! ♡", GRAY, "⚪-closed"),
}


@bot.tree.command(name="status", description="Update the shop status.")
@app_commands.guild_only()
@app_commands.choices(state=[
    app_commands.Choice(name="Available", value="available"),
    app_commands.Choice(name="Busy", value="busy"),
    app_commands.Choice(name="Closed", value="closed"),
])
async def status(interaction: discord.Interaction, state: app_commands.Choice[str]):
    if not is_staff(interaction):
        return await safe_send(interaction, "❌ Only staff can update the status.", ephemeral=True)

    # Read the persisted channel ID first. A missing ID means setupstatus
    # has not been run (or the database record does not contain this setting).
    cfg = get_guild_config(interaction.guild.id)
    raw_channel_id = cfg.get("status_channel_id")
    if not raw_channel_id:
        return await safe_send(
            interaction,
            "❌ Status channel isn't configured. An administrator must run /setupstatus and select the status channel.",
            ephemeral=True,
        )

    # guild.get_channel() only checks the local cache. Fall back to the API so
    # a valid channel saved in PostgreSQL is not mistaken for an unconfigured one.
    try:
        channel_id = int(raw_channel_id)
        channel = interaction.guild.get_channel(channel_id)
        if channel is None:
            channel = await bot.fetch_channel(channel_id)
    except (TypeError, ValueError):
        log.error("Invalid status_channel_id in config: %r", raw_channel_id)
        return await safe_send(
            interaction,
            "❌ The saved status channel ID is invalid. Please run /setupstatus again.",
            ephemeral=True,
        )
    except discord.NotFound:
        return await safe_send(
            interaction,
            "❌ The saved status channel no longer exists. Please run /setupstatus again.",
            ephemeral=True,
        )
    except discord.Forbidden:
        return await safe_send(
            interaction,
            "❌ I cannot access the saved status channel. Check my channel permissions, then run /setupstatus again.",
            ephemeral=True,
        )

    if not isinstance(channel, discord.TextChannel) or channel.guild.id != interaction.guild_id:
        return await safe_send(
            interaction,
            "❌ The saved status channel is not a text channel in this server. Please run /setupstatus again.",
            ephemeral=True,
        )

    missing = missing_bot_permissions(
        channel,
        ("View Channel", "view_channel"),
        ("Read Message History", "read_message_history"),
        ("Send Messages", "send_messages"),
    )
    if missing:
        return await safe_send(interaction, format_missing(missing, "the status channel"), ephemeral=True)

    # One shared cooldown per server, so staff members cannot trigger overlapping
    # status edits by taking turns. Unauthorized users do not consume the cooldown.
    now = discord.utils.utcnow().timestamp()
    last_changed = max(float(cfg.get("status_last_changed_ts") or 0), STATUS_LAST_CHANGED.get(interaction.guild_id, 0))
    remaining = STATUS_COOLDOWN_SECONDS - (now - last_changed)
    if remaining > 0:
        return await safe_send(
            interaction,
            f"⏳ Please wait **{remaining:.0f} seconds** before changing the shop status again.",
            ephemeral=True,
        )

    # Reserve the cooldown before making API calls to prevent concurrent commands.
    STATUS_LAST_CHANGED[interaction.guild_id] = now
    cfg["status_last_changed_ts"] = int(now)
    await asyncio.to_thread(save_config, cfg, interaction.guild.id)

    title, description, color, channel_name = STATES[state.value]
    try:
        # Reuse the existing status post instead of sending a new one every time.
        # Also clean up older status posts left by previous versions of the command.
        status_titles = {item[0] for item in STATES.values()}
        status_messages = []
        async for message in channel.history(limit=100):
            if (
                message.author.id == bot.user.id
                and any(embed.title in status_titles for embed in message.embeds if embed.title)
            ):
                status_messages.append(message)

        embed = styled_embed(title, description, color)
        if status_messages:
            primary = status_messages[0]  # history is newest-first
            await primary.edit(embed=embed)
            for duplicate in status_messages[1:]:
                try:
                    await duplicate.delete()
                except discord.HTTPException as delete_error:
                    log.warning("Could not remove duplicate status message %s: %s", duplicate.id, delete_error)
        else:
            await channel.send(embed=embed)

        await send_mod_log(interaction.guild, "Shop status changed", f"Status set to **{state.name}** by {interaction.user.mention}.", color)

        # Queue the channel rename so edits are serialized and spaced out.
        # The per-server cooldown above prevents staff from rapidly changing status.
        pending_renames[channel.id] = channel_name
        await safe_send(interaction, f"♡ Shop status changed to **{state.name}**.", ephemeral=True)
    except discord.HTTPException as error:
        log.error("Status HTTP error: %s", error)
        await safe_send(interaction, "❌ Discord rejected the status update.", ephemeral=True)


# =========================================================
# SAY (native RoleSelect)
# =========================================================

class SayView(discord.ui.View):
    def __init__(self, interaction: discord.Interaction, channel: discord.TextChannel, message: str):
        super().__init__(timeout=120)
        self.origin = interaction
        self.author = interaction.user
        self.channel = channel
        self.message = message
        self.selected_roles: list[discord.Role] = []

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author.id:
            await interaction.response.send_message(
                "❌ Only the person who used `/say` can use this.", ephemeral=True
            )
            return False
        return True

    async def on_timeout(self):
        try:
            await self.origin.edit_original_response(
                content="⌛ This announcement menu expired. Run `/say` again.", view=None
            )
        except discord.HTTPException:
            pass

    @discord.ui.select(
        cls=discord.ui.RoleSelect,
        placeholder="♡ Choose the role(s) to mention (optional)...",
        min_values=0,
        max_values=25,
    )
    async def pick_roles(self, interaction: discord.Interaction, select: discord.ui.RoleSelect):
        self.selected_roles = list(select.values)
        await interaction.response.defer()

    @discord.ui.button(label="Send Announcement ♡", style=discord.ButtonStyle.success, emoji="📢")
    async def send(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild = interaction.guild
        actor = interaction.user
        me = guild.me if guild else None
        if guild is None or me is None:
            return await interaction.response.send_message("❌ This server is no longer available.", ephemeral=True)

        # Only allow roles the staff member and the bot could both legitimately handle.
        bad = []
        for role in self.selected_roles:
            too_high_for_bot = role >= me.top_role
            too_high_for_actor = (
                actor.id != guild.owner_id
                and not actor.guild_permissions.administrator
                and role >= actor.top_role
            )
            if role.is_default() or role.managed or too_high_for_bot or too_high_for_actor:
                bad.append(role.name)
        if bad:
            return await interaction.response.send_message(
                "❌ You can't mention these roles: " + ", ".join(f"**{esc(n)}**" for n in bad),
                ephemeral=True,
            )

        needed = [
            ("View Channel", "view_channel"),
            ("Send Messages", "send_messages"),
            ("Embed Links", "embed_links"),
        ]
        if any(not r.mentionable for r in self.selected_roles):
            needed.append(("Mention Everyone", "mention_everyone"))
        missing = missing_bot_permissions(self.channel, *needed)
        if missing:
            return await interaction.response.send_message(format_missing(missing, "that channel"), ephemeral=True)

        content = " ".join(r.mention for r in self.selected_roles) or None
        embed = styled_embed(
            title="୨୧・𝘢𝘯𝘯𝘰𝘶𝘯𝘤𝘦𝘮𝘦𝘯𝘵 ♡・୨୧",
            description="╭・₊˚⊹ **hello everyone!** ⊹˚₊・╮\n\n" + self.message + "\n\n╰・₊˚⊹ ♡ ⊹˚₊・╯",
        )
        embed.set_footer(text="♡ thank you for being part of our community ♡")

        try:
            await self.channel.send(
                content=content,
                embed=embed,
                allowed_mentions=discord.AllowedMentions(roles=self.selected_roles),
            )
            await interaction.response.edit_message(
                content=f"♡ Announcement sent to {self.channel.mention}.", view=None
            )
            self.stop()
        except discord.HTTPException as error:
            log.error("Say HTTP error: %s", error)
            await interaction.response.send_message("❌ Discord rejected the announcement.", ephemeral=True)


@bot.tree.command(name="say", description="Send an announcement.")
@app_commands.guild_only()
@app_commands.describe(channel="Channel to announce in", message="Announcement message")
async def say(interaction: discord.Interaction, channel: discord.TextChannel, message: str):
    if not is_staff(interaction):
        return await safe_send(interaction, "❌ Only staff can use `/say`.", ephemeral=True)

    message = message.strip()
    if not message:
        return await safe_send(interaction, "❌ The announcement cannot be empty.", ephemeral=True)
    if len(message) > 3800:
        return await safe_send(interaction, "❌ Keep the announcement under **3800 characters**.", ephemeral=True)

    missing = missing_bot_permissions(
        channel,
        ("View Channel", "view_channel"),
        ("Send Messages", "send_messages"),
        ("Embed Links", "embed_links"),
    )
    if missing:
        return await safe_send(interaction, format_missing(missing, "that channel"), ephemeral=True)

    view = SayView(interaction, channel, message)
    await safe_send(
        interaction,
        "୨୧・♡ **Choose the role(s) to mention** ♡・୨୧\n\n"
        "You can select multiple roles (or none), then press **Send Announcement ♡**.",
        view=view,
        ephemeral=True,
    )


# =========================================================
# MODERATION
# =========================================================

TIMEOUT_RE = re.compile(r"(\d+)\s*(s|m|h|d|w)")
TIMEOUT_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def parse_timeout_duration(value: str):
    """Parse 10m, 1h, 2d, 1w. Returns a timedelta or None (max 28 days)."""
    match = TIMEOUT_RE.fullmatch(value.strip().lower())
    if not match:
        return None
    seconds = int(match.group(1)) * TIMEOUT_UNITS[match.group(2)]
    if seconds < 1 or seconds > 28 * 86400:
        return None
    return timedelta(seconds=seconds)


@bot.tree.command(name="warn", description="Warn a user.")
@app_commands.guild_only()
@app_commands.describe(user="User to warn", reason="Reason")
async def warn(interaction: discord.Interaction, user: discord.Member, reason: str):
    if not is_staff(interaction):
        return await safe_send(interaction, "❌ Only staff can warn users.", ephemeral=True)
    reason = clean_reason(reason)
    if len(reason) > 500:
        return await safe_send(interaction, "❌ Keep the reason under **500 characters**.", ephemeral=True)
    error = member_hierarchy_error(interaction, user)
    if error:
        return await safe_send(interaction, error, ephemeral=True)

    dm_sent = True
    try:
        embed = styled_embed("⚠️ You have been warned", f"Reason: **{esc(reason)}**", RED)
        embed.set_footer(text="ali's adm house")
        await user.send(embed=embed)
    except discord.HTTPException:
        dm_sent = False

    suffix = "" if dm_sent else " The user could not receive the DM."
    await safe_send(
        interaction,
        f"⚠️ Warned {user.mention}.\nReason: **{esc(reason)}**{suffix}",
        ephemeral=True,
    )
    await send_mod_log(interaction.guild, "Member warned", f"Target: {user.mention} ({user.id})\nModerator: {interaction.user.mention}\nReason: {esc(reason)}", RED)


@bot.tree.command(name="clear", description="Delete recent messages.")
@app_commands.guild_only()
@app_commands.describe(amount="Number of messages to delete (1-100)")
async def clear(interaction: discord.Interaction, amount: app_commands.Range[int, 1, 100]):
    channel = interaction.channel
    if not is_staff(interaction):
        return await safe_send(interaction, "❌ Only staff can clear messages.", ephemeral=True)
    if not isinstance(channel, discord.TextChannel):
        return await safe_send(interaction, "❌ This command can only be used in a text channel.", ephemeral=True)

    missing = missing_bot_permissions(
        channel,
        ("View Channel", "view_channel"),
        ("Read Message History", "read_message_history"),
        ("Manage Messages", "manage_messages"),
    )
    if missing:
        return await safe_send(interaction, format_missing(missing, "this channel"), ephemeral=True)

    await interaction.response.defer(ephemeral=True)
    try:
        deleted = await channel.purge(limit=amount, reason=f"Cleared by {interaction.user}")
    except discord.Forbidden:
        return await interaction.followup.send("❌ Discord denied the deletion. Check **Manage Messages**.", ephemeral=True)
    except discord.HTTPException as error:
        log.error("Clear HTTP error: %s", error)
        return await interaction.followup.send("❌ Discord returned an error while clearing messages.", ephemeral=True)

    if not deleted:
        return await interaction.followup.send("❌ There were no messages I could delete.", ephemeral=True)
    await interaction.followup.send(f"🗑️ Deleted **{len(deleted)}** message(s).", ephemeral=True)
    await send_mod_log(interaction.guild, "Messages cleared", f"Moderator: {interaction.user.mention}\nChannel: {channel.mention}\nDeleted: {len(deleted)} messages.", RED)


@bot.tree.command(name="giverole", description="Give a role to a user.")
@app_commands.guild_only()
async def giverole(interaction: discord.Interaction, user: discord.Member, role: discord.Role):
    if not is_staff(interaction):
        return await safe_send(interaction, "❌ Only staff can give roles.", ephemeral=True)

    guild = interaction.guild
    actor = interaction.user
    me = guild.me
    if role.is_default() or role.managed:
        return await safe_send(interaction, "❌ You cannot give @everyone or a managed/integration role.", ephemeral=True)
    if me is None or not me.guild_permissions.manage_roles:
        return await safe_send(interaction, "❌ I need **Manage Roles** to give roles.", ephemeral=True)
    if role >= me.top_role:
        return await safe_send(interaction, "❌ I cannot give that role because it is too high for my role hierarchy.", ephemeral=True)
    if actor.id != guild.owner_id and not actor.guild_permissions.administrator and role >= actor.top_role:
        return await safe_send(interaction, "❌ You cannot give a role equal to or higher than your highest role.", ephemeral=True)
    if role in user.roles:
        return await safe_send(interaction, f"❌ {user.mention} already has {role.mention}.", ephemeral=True)

    try:
        await user.add_roles(role, reason=f"Given by {interaction.user}")
        await safe_send(interaction, f"✅ Gave {user.mention} {role.mention}.", ephemeral=True)
        await send_mod_log(guild, "Role added", f"Target: {user.mention}\nRole: {role.mention}\nBy: {actor.mention}", GREEN)
    except discord.Forbidden:
        await safe_send(interaction, "❌ Discord denied the role change. Check **Manage Roles** and hierarchy.", ephemeral=True)
    except discord.HTTPException as error:
        log.error("Give role HTTP error: %s", error)
        await safe_send(interaction, "❌ Discord rejected the role change.", ephemeral=True)


@bot.tree.command(name="mute", description="Timeout a user for a specified duration.")
@app_commands.guild_only()
@app_commands.describe(
    user="The user to mute",
    duration="How long? Example: 10m, 1h, 1d, 1w (max 28d)",
    reason="Why are you muting this user?",
)
async def mute(
    interaction: discord.Interaction,
    user: discord.Member,
    duration: str = "10m",
    reason: str = "No reason provided",
):
    if not is_staff(interaction):
        return await safe_send(interaction, "❌ Only staff can mute users.", ephemeral=True)
    error = member_hierarchy_error(interaction, user)
    if error:
        return await safe_send(interaction, error, ephemeral=True)

    timeout_duration = parse_timeout_duration(duration)
    if timeout_duration is None:
        return await safe_send(
            interaction,
            "❌ Invalid mute duration. Use something like **10m**, **1h**, **1d**, or **1w**. Maximum is **28d**.",
            ephemeral=True,
        )
    reason = clean_reason(reason)
    if len(reason) > 500:
        return await safe_send(interaction, "❌ Keep the reason under **500 characters**.", ephemeral=True)

    me = interaction.guild.me
    if me is None or not me.guild_permissions.moderate_members:
        return await safe_send(interaction, "❌ I need **Moderate Members** permission to mute/timeout users.", ephemeral=True)

    try:
        await user.timeout(timeout_duration, reason=reason)
        await send_mod_log(interaction.guild, "Member timed out", f"Target: {user.mention}\nModerator: {interaction.user.mention}\nDuration: {duration}\nReason: {esc(reason)}", RED)
        await safe_send(
            interaction,
            f"🔇 Muted {user.mention} for **{duration.strip().lower()}**.\nReason: **{esc(reason)}**",
            ephemeral=True,
        )
    except discord.Forbidden:
        await safe_send(interaction, "❌ Discord denied the timeout. Check **Moderate Members** and role hierarchy.", ephemeral=True)
    except discord.HTTPException as error:
        log.error("Mute HTTP error: %s", error)
        await safe_send(interaction, "❌ Discord rejected the timeout.", ephemeral=True)


@bot.tree.command(name="unmute", description="Remove a user's timeout.")
@app_commands.guild_only()
@app_commands.describe(user="The user to unmute")
async def unmute(interaction: discord.Interaction, user: discord.Member):
    if not is_staff(interaction):
        return await safe_send(interaction, "❌ Only staff can unmute users.", ephemeral=True)
    error = member_hierarchy_error(interaction, user)
    if error:
        return await safe_send(interaction, error, ephemeral=True)

    me = interaction.guild.me
    if me is None or not me.guild_permissions.moderate_members:
        return await safe_send(interaction, "❌ I need **Moderate Members** permission to remove timeouts.", ephemeral=True)

    try:
        await user.timeout(None, reason=f"Unmuted by {interaction.user}")
        await safe_send(interaction, f"🔊 Unmuted {user.mention}.", ephemeral=True)
        await send_mod_log(interaction.guild, "Timeout removed", f"Target: {user.mention}\nModerator: {interaction.user.mention}", GREEN)
    except discord.Forbidden:
        await safe_send(interaction, "❌ Discord denied the unmute. Check **Moderate Members** and role hierarchy.", ephemeral=True)
    except discord.HTTPException as error:
        log.error("Unmute HTTP error: %s", error)
        await safe_send(interaction, "❌ Discord rejected the unmute.", ephemeral=True)


@bot.tree.command(name="kick", description="Kick a user.")
@app_commands.guild_only()
@app_commands.describe(user="The user to kick", reason="Why are you kicking this user?")
async def kick(interaction: discord.Interaction, user: discord.Member, reason: str = "No reason provided"):
    if not is_staff(interaction):
        return await safe_send(interaction, "❌ Only staff can kick users.", ephemeral=True)
    guild = interaction.guild
    error = member_hierarchy_error(interaction, user)
    if error:
        return await safe_send(interaction, error, ephemeral=True)
    reason = clean_reason(reason)
    if len(reason) > 500:
        return await safe_send(interaction, "❌ Keep the reason under **500 characters**.", ephemeral=True)
    if guild.me is None or not guild.me.guild_permissions.kick_members:
        return await safe_send(interaction, "❌ I need **Kick Members** permission.", ephemeral=True)

    dm_sent = await dm_removal_notice(user, guild, "kicked", "👢", reason)
    try:
        await user.kick(reason=reason)
        await send_mod_log(guild, "Member kicked", f"Target: {user.mention} ({user.id})\nModerator: {interaction.user.mention}\nReason: {esc(reason)}", RED)
        dm_status = "📩 DM sent to the user." if dm_sent else "⚠️ I could not DM the user (their DMs may be disabled)."
        await safe_send(
            interaction,
            f"👢 Kicked {user.mention}.\nReason: **{esc(reason)}**\n{dm_status}",
            ephemeral=True,
        )
    except discord.Forbidden:
        await safe_send(interaction, "❌ Discord denied the kick. Check **Kick Members** and role hierarchy.", ephemeral=True)
    except discord.HTTPException as error:
        log.error("Kick HTTP error: %s", error)
        await safe_send(interaction, "❌ Discord rejected the kick.", ephemeral=True)


async def dm_removal_notice(user, guild, verb, emoji, reason):
    try:
        await user.send(
            f"{emoji} You have been {verb} from **{esc(guild.name)}**.\n\n"
            f"Reason: **{esc(reason)}**"
        )
        return True
    except (discord.Forbidden, discord.HTTPException):
        return False


@bot.tree.command(name="ban", description="Ban a user (works even if they already left).")
@app_commands.guild_only()
@app_commands.describe(user="The user to ban", reason="Why are you banning this user?")
async def ban(interaction: discord.Interaction, user: discord.User, reason: str = "No reason provided"):
    if not is_staff(interaction):
        return await safe_send(interaction, "❌ Only staff can ban users.", ephemeral=True)
    guild = interaction.guild

    member = guild.get_member(user.id)
    target = member or user
    error = member_hierarchy_error(interaction, target)
    if error:
        return await safe_send(interaction, error, ephemeral=True)
    reason = clean_reason(reason)
    if len(reason) > 500:
        return await safe_send(interaction, "❌ Keep the reason under **500 characters**.", ephemeral=True)
    if guild.me is None or not guild.me.guild_permissions.ban_members:
        return await safe_send(interaction, "❌ I need **Ban Members** permission.", ephemeral=True)

    dm_sent = False
    if member is not None:
        dm_sent = await dm_removal_notice(member, guild, "banned", "🚫", reason)

    try:
        await guild.ban(user, reason=reason)
        await send_mod_log(guild, "Member banned", f"Target: {user} ({user.id})\nModerator: {interaction.user.mention}\nReason: {esc(reason)}", RED)
        dm_status = "\n📩 DM sent to the user." if dm_sent else ""
        await safe_send(
            interaction,
            f"🚫 Banned {user.mention}.\nReason: **{esc(reason)}**{dm_status}",
            ephemeral=True,
        )
    except discord.Forbidden:
        await safe_send(interaction, "❌ Discord denied the ban. Check **Ban Members** and role hierarchy.", ephemeral=True)
    except discord.HTTPException as error:
        log.error("Ban HTTP error: %s", error)
        await safe_send(interaction, "❌ Discord rejected the ban.", ephemeral=True)


@bot.tree.command(name="unban", description="Unban a user by their Discord ID.")
@app_commands.guild_only()
@app_commands.describe(user_id="The user's Discord ID")
async def unban(interaction: discord.Interaction, user_id: str):
    if not is_staff(interaction):
        return await safe_send(interaction, "❌ Only staff can unban users.", ephemeral=True)
    guild = interaction.guild
    if guild.me is None or not guild.me.guild_permissions.ban_members:
        return await safe_send(interaction, "❌ I need **Ban Members** permission to unban users.", ephemeral=True)

    user_id = user_id.strip()
    if not user_id.isdigit():
        return await safe_send(interaction, "❌ Enter a valid Discord user ID.", ephemeral=True)

    try:
        target_id = int(user_id)
        user = await bot.fetch_user(target_id)
        await guild.unban(user, reason=f"Unbanned by {interaction.user}")
        await safe_send(interaction, f"✅ Unbanned **{esc(str(user))}** (`{target_id}`).", ephemeral=True)
        await send_mod_log(guild, "Member unbanned", f"Target: {esc(str(user))} ({target_id})\nModerator: {interaction.user.mention}", GREEN)
    except discord.NotFound:
        await safe_send(interaction, "❌ That user is not banned, or the user ID does not exist.", ephemeral=True)
    except discord.Forbidden:
        await safe_send(interaction, "❌ Discord denied the unban. Check **Ban Members** permission.", ephemeral=True)
    except discord.HTTPException as error:
        log.error("Unban HTTP error: %s", error)
        await safe_send(interaction, "❌ Discord rejected the unban.", ephemeral=True)


async def set_channel_lock(interaction, channel, locked: bool, reason: str):
    if not is_staff(interaction):
        return await safe_send(interaction, f"❌ Only staff can {'lock' if locked else 'unlock'} channels.", ephemeral=True)
    guild = interaction.guild
    target = channel or interaction.channel
    if not isinstance(target, discord.TextChannel):
        return await safe_send(interaction, "❌ Invalid text channel.", ephemeral=True)

    missing = missing_bot_permissions(
        target,
        ("View Channel", "view_channel"),
        ("Manage Channels", "manage_channels"),
    )
    if missing:
        return await safe_send(interaction, format_missing(missing, "that channel"), ephemeral=True)

    reason = clean_reason(reason)
    try:
        await target.set_permissions(
            guild.default_role,
            send_messages=False if locked else None,
            reason=reason,
        )
        await send_mod_log(guild, "Channel locked" if locked else "Channel unlocked", f"Channel: {target.mention}\nModerator: {interaction.user.mention}\nReason: {esc(reason)}", RED if locked else GREEN)
        icon, word = ("🔒", "Locked") if locked else ("🔓", "Unlocked")
        await safe_send(interaction, f"{icon} {word} {target.mention}.\nReason: **{esc(reason)}**", ephemeral=True)
    except discord.Forbidden:
        await safe_send(interaction, "❌ Discord denied the change. Check **Manage Channels**.", ephemeral=True)
    except discord.HTTPException as error:
        log.error("Lock/unlock HTTP error: %s", error)
        await safe_send(interaction, "❌ Discord rejected the channel change.", ephemeral=True)


@bot.tree.command(name="lockchannel", description="Lock a channel.")
@app_commands.guild_only()
async def lockchannel(
    interaction: discord.Interaction,
    channel: discord.TextChannel | None = None,
    reason: str = "No reason provided",
):
    await set_channel_lock(interaction, channel, True, reason)


@bot.tree.command(name="unlockchannel", description="Unlock a channel.")
@app_commands.guild_only()
async def unlockchannel(
    interaction: discord.Interaction,
    channel: discord.TextChannel | None = None,
    reason: str = "No reason provided",
):
    await set_channel_lock(interaction, channel, False, reason)



# ===== Orders, staff metrics, appeals and safety controls =====
def feature_db_connect():
    url = os.getenv("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL is not configured.")
    conn = psycopg.connect(url, connect_timeout=10)
    conn.execute("""CREATE TABLE IF NOT EXISTS shop_orders (
        id BIGSERIAL PRIMARY KEY, guild_id BIGINT NOT NULL, customer_id BIGINT NOT NULL,
        created_by BIGINT NOT NULL, description TEXT NOT NULL, amount NUMERIC(12,2),
        status TEXT NOT NULL DEFAULT 'pending', created_at TIMESTAMPTZ DEFAULT NOW(),
        updated_at TIMESTAMPTZ DEFAULT NOW())""")
    conn.execute("""CREATE TABLE IF NOT EXISTS staff_activity (
        id BIGSERIAL PRIMARY KEY, guild_id BIGINT NOT NULL, staff_id BIGINT NOT NULL,
        action TEXT NOT NULL, created_at TIMESTAMPTZ DEFAULT NOW())""")
    conn.execute("""CREATE TABLE IF NOT EXISTS moderation_appeals (
        id BIGSERIAL PRIMARY KEY, guild_id BIGINT NOT NULL, user_id BIGINT NOT NULL,
        case_reference TEXT NOT NULL, details TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
        reviewed_by BIGINT, review_note TEXT, created_at TIMESTAMPTZ DEFAULT NOW(),
        reviewed_at TIMESTAMPTZ)""")
    return conn


def record_staff_activity(guild_id, staff_id, action):
    try:
        with feature_db_connect() as conn:
            conn.execute("INSERT INTO staff_activity (guild_id,staff_id,action) VALUES (%s,%s,%s)",
                         (int(guild_id), int(staff_id), str(action)[:80]))
    except Exception:
        log.exception("Could not record staff activity.")


@bot.tree.command(name="createorder", description="Create and track a customer order.")
@app_commands.guild_only()
async def createorder(interaction: discord.Interaction, customer: discord.Member, description: str, amount: app_commands.Range[float, 0, 100000000] | None = None):
    if not is_staff(interaction):
        return await safe_send(interaction, "❌ Only staff can create orders.", ephemeral=True)
    description = description.strip()
    if not description or len(description) > 800:
        return await safe_send(interaction, "❌ Order description must be 1–800 characters.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    try:
        with feature_db_connect() as conn:
            order_id = conn.execute("INSERT INTO shop_orders (guild_id,customer_id,created_by,description,amount) VALUES (%s,%s,%s,%s,%s) RETURNING id",
                (interaction.guild.id, customer.id, interaction.user.id, description, amount)).fetchone()[0]
        await asyncio.to_thread(record_staff_activity, interaction.guild.id, interaction.user.id, "order_created")
        try:
            await customer.send(embed=styled_embed(f"🧾 Order #{order_id} created",
                f"**Details:** {esc(description)}\n**Amount:** {f'₱{amount:,.2f}' if amount is not None else 'Not set'}\n**Status:** PENDING"))
        except discord.HTTPException:
            pass
        await send_mod_log(interaction.guild, "Order created", f"Order #{order_id} for {customer.mention}, created by {interaction.user.mention}.", GREEN)
        await interaction.followup.send(f"✅ Created order **#{order_id}** for {customer.mention}.", ephemeral=True)
    except Exception as error:
        log.exception("Order creation failed.")
        await interaction.followup.send(f"❌ Could not create order ({type(error).__name__}).", ephemeral=True)


@bot.tree.command(name="orderstatus", description="Update an order status.")
@app_commands.guild_only()
async def orderstatus(interaction: discord.Interaction, order_id: app_commands.Range[int, 1, 2147483647], status: str):
    if not is_staff(interaction):
        return await safe_send(interaction, "❌ Only staff can update orders.", ephemeral=True)
    status = status.strip().lower()
    if status not in {"pending", "processing", "completed", "cancelled"}:
        return await safe_send(interaction, "❌ Use pending, processing, completed, or cancelled.", ephemeral=True)
    try:
        with feature_db_connect() as conn:
            row = conn.execute("UPDATE shop_orders SET status=%s,updated_at=NOW() WHERE id=%s AND guild_id=%s RETURNING customer_id,description",
                               (status, order_id, interaction.guild.id)).fetchone()
        if not row:
            return await safe_send(interaction, f"❌ Order #{order_id} not found.", ephemeral=True)
        customer_id, description = row
        await asyncio.to_thread(record_staff_activity, interaction.guild.id, interaction.user.id, "order_" + status)
        customer = interaction.guild.get_member(customer_id)
        if customer:
            try:
                await customer.send(embed=styled_embed(f"📦 Order #{order_id} updated", f"Your order is now **{status.upper()}**.\n{esc(description)}"))
            except discord.HTTPException:
                pass
        await send_mod_log(interaction.guild, "Order status updated", f"Order #{order_id} → **{status.upper()}** by {interaction.user.mention}.", GREEN if status == "completed" else GRAY)
        await safe_send(interaction, f"✅ Order **#{order_id}** is now **{status.upper()}**.", ephemeral=True)
    except Exception as error:
        log.exception("Order status update failed.")
        await safe_send(interaction, f"❌ Update failed ({type(error).__name__}).", ephemeral=True)


@bot.tree.command(name="orders", description="View recent shop orders.")
@app_commands.guild_only()
async def orders(interaction: discord.Interaction, status: str | None = None):
    if not is_staff(interaction):
        return await safe_send(interaction, "❌ Only staff can view orders.", ephemeral=True)
    if status and status.lower() not in {"pending", "processing", "completed", "cancelled"}:
        return await safe_send(interaction, "❌ Invalid status filter.", ephemeral=True)
    try:
        with feature_db_connect() as conn:
            if status:
                rows = conn.execute("SELECT id,customer_id,description,amount,status FROM shop_orders WHERE guild_id=%s AND status=%s ORDER BY id DESC LIMIT 15", (interaction.guild.id, status.lower())).fetchall()
            else:
                rows = conn.execute("SELECT id,customer_id,description,amount,status FROM shop_orders WHERE guild_id=%s ORDER BY id DESC LIMIT 15", (interaction.guild.id,)).fetchall()
        if not rows:
            return await safe_send(interaction, "No orders found.", ephemeral=True)
        lines = [f"**#{oid}** · <@{cid}> · **{state.upper()}** · {f'₱{amount:,.2f}' if amount is not None else 'No amount'}\n{esc(desc[:100])}" for oid,cid,desc,amount,state in rows]
        await safe_send(interaction, embed=styled_embed("🧾 Recent orders", "\n\n".join(lines)), ephemeral=True)
    except Exception as error:
        log.exception("Order list failed.")
        await safe_send(interaction, f"❌ Could not load orders ({type(error).__name__}).", ephemeral=True)


@bot.tree.command(name="staffstats", description="View staff activity from the last 30 days.")
@app_commands.guild_only()
async def staffstats(interaction: discord.Interaction, member: discord.Member | None = None):
    if not is_staff(interaction):
        return await safe_send(interaction, "❌ Only staff can view staff statistics.", ephemeral=True)
    target = member or interaction.user
    try:
        with feature_db_connect() as conn:
            activity = conn.execute("SELECT action,COUNT(*) FROM staff_activity WHERE guild_id=%s AND staff_id=%s AND created_at >= NOW()-INTERVAL '30 days' GROUP BY action ORDER BY COUNT(*) DESC", (interaction.guild.id, target.id)).fetchall()
            completed = conn.execute("SELECT COUNT(*) FROM shop_orders WHERE guild_id=%s AND created_by=%s AND status='completed' AND updated_at >= NOW()-INTERVAL '30 days'", (interaction.guild.id, target.id)).fetchone()[0]
        lines = "\n".join(f"• **{action.replace('_',' ').title()}:** {count}" for action,count in activity) or "No tracked actions yet."
        await safe_send(interaction, embed=styled_embed(f"📊 Staff stats · {target.display_name}", f"**Completed orders created:** {completed}\n\n{lines}"), ephemeral=True)
    except Exception as error:
        log.exception("Staff stats failed.")
        await safe_send(interaction, f"❌ Could not load stats ({type(error).__name__}).", ephemeral=True)


@bot.tree.command(name="appeal", description="Submit an appeal for a moderation action.")
@app_commands.guild_only()
async def appeal(interaction: discord.Interaction, case_reference: str, explanation: str):
    case_reference, explanation = case_reference.strip(), explanation.strip()
    if not case_reference or len(case_reference)>100 or not explanation or len(explanation)>1500:
        return await safe_send(interaction, "❌ Provide a case reference (max 100 chars) and explanation (max 1500).", ephemeral=True)
    try:
        with feature_db_connect() as conn:
            appeal_id = conn.execute("INSERT INTO moderation_appeals (guild_id,user_id,case_reference,details) VALUES (%s,%s,%s,%s) RETURNING id",
                (interaction.guild.id, interaction.user.id, case_reference, explanation)).fetchone()[0]
        await send_mod_log(interaction.guild, "📨 New moderation appeal", f"Appeal **#{appeal_id}** from {interaction.user.mention}\n**Case:** {esc(case_reference)}\n**Explanation:** {esc(explanation)}", PINK)
        await safe_send(interaction, f"✅ Your appeal **#{appeal_id}** was submitted to staff.", ephemeral=True)
    except Exception as error:
        log.exception("Appeal submission failed.")
        await safe_send(interaction, f"❌ Appeal submission failed ({type(error).__name__}).", ephemeral=True)


@bot.tree.command(name="reviewappeal", description="Accept or deny a moderation appeal.")
@app_commands.guild_only()
async def reviewappeal(interaction: discord.Interaction, appeal_id: app_commands.Range[int, 1, 2147483647], decision: str, note: str = "No additional note"):
    if not is_staff(interaction):
        return await safe_send(interaction, "❌ Only staff can review appeals.", ephemeral=True)
    decision = decision.strip().lower()
    if decision not in {"accepted", "denied"}:
        return await safe_send(interaction, "❌ Decision must be accepted or denied.", ephemeral=True)
    try:
        with feature_db_connect() as conn:
            row = conn.execute("UPDATE moderation_appeals SET status=%s,reviewed_by=%s,review_note=%s,reviewed_at=NOW() WHERE id=%s AND guild_id=%s AND status='pending' RETURNING user_id,case_reference",
                (decision, interaction.user.id, note[:1000], appeal_id, interaction.guild.id)).fetchone()
        if not row:
            return await safe_send(interaction, "❌ Pending appeal not found.", ephemeral=True)
        user_id, case_ref = row
        target = interaction.guild.get_member(user_id)
        if target:
            try:
                await target.send(embed=styled_embed(f"Appeal #{appeal_id} {decision}", f"Your appeal for **{esc(case_ref)}** was **{decision}**.\nStaff note: {esc(note[:1000])}"))
            except discord.HTTPException:
                pass
        await send_mod_log(interaction.guild, "Appeal reviewed", f"Appeal #{appeal_id} **{decision}** by {interaction.user.mention}.", GREEN if decision == "accepted" else RED)
        await safe_send(interaction, f"✅ Appeal **#{appeal_id}** marked **{decision}**.", ephemeral=True)
    except Exception as error:
        log.exception("Appeal review failed.")
        await safe_send(interaction, f"❌ Appeal review failed ({type(error).__name__}).", ephemeral=True)


raid_join_times = {}
raid_last_alert = {}
spam_windows = {}


@bot.listen("on_member_join")
async def raid_join_tracker(member: discord.Member):
    raid_join_times.setdefault(member.guild.id, []).append(discord.utils.utcnow().timestamp())


async def process_raid_alerts():
    while True:
        try:
            now = discord.utils.utcnow().timestamp()
            for guild in bot.guilds:
                joins = raid_join_times.setdefault(guild.id, [])
                joins[:] = [stamp for stamp in joins if now-stamp <= 20]
                if len(joins) >= 8 and now-raid_last_alert.get(guild.id,0) >= 300:
                    raid_last_alert[guild.id] = now
                    await send_mod_log(guild, "⚠️ Possible join raid", f"Detected **{len(joins)} joins within 20 seconds**. No members were automatically removed; review the join list and Discord AutoMod.", RED)
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Raid alert worker failed.")
            await asyncio.sleep(5)


def is_member_staff(member: discord.Member):
    if member.guild_permissions.administrator:
        return True
    ids = set(get_staff_role_ids(member.guild.id))
    if ids:
        return any(role.id in ids for role in member.roles)
    return member.guild_permissions.manage_channels


@bot.listen("on_message")
async def anti_spam_guard(message: discord.Message):
    if message.guild is None or message.author.bot or not isinstance(message.author, discord.Member) or is_member_staff(message.author):
        return
    now = discord.utils.utcnow().timestamp()
    key = (message.guild.id, message.author.id)
    recent = spam_windows.setdefault(key, [])
    recent[:] = [(stamp, text) for stamp,text in recent if now-stamp <= 12]
    body = (message.content or "").strip().lower()
    recent.append((now, body))
    rapid = len(recent) >= 7
    duplicate = bool(body) and sum(1 for _,old in recent if old == body) >= 3
    if not rapid and not duplicate:
        return
    try:
        await message.delete()
    except discord.HTTPException:
        pass
    try:
        await message.author.timeout(timedelta(seconds=45), reason="Automatic anti-spam protection")
    except discord.HTTPException:
        pass
    await send_mod_log(message.guild, "🛡️ Anti-spam action", f"{message.author.mention} triggered spam detection in {message.channel.mention}. Message deletion and a 45-second timeout were attempted.", RED)
    spam_windows[key] = []



# =========================================================
# ERRORS
# =========================================================

@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return
    if isinstance(error, commands.NoPrivateMessage):
        return await ctx.send("❌ This command can only be used in a server.", delete_after=10)
    if isinstance(error, commands.MissingRequiredArgument):
        return await ctx.send(f"❌ Missing argument: **{error.param.name}**.", delete_after=10)
    if isinstance(error, commands.BadArgument):
        return await ctx.send("❌ One of the command arguments is invalid.", delete_after=10)
    log.error("Prefix command error: %s: %s", type(error).__name__, error, exc_info=error)


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    original = error
    while hasattr(original, "original"):
        original = original.original

    name = interaction.command.name if interaction.command else "unknown"
    log.error(
        "Slash command /%s failed (user %s, guild %s): %s: %s",
        name, interaction.user.id, interaction.guild_id,
        type(original).__name__, original, exc_info=original,
    )

    if isinstance(original, app_commands.CommandOnCooldown):
        message = f"⏳ Please wait {original.retry_after:.0f}s before using this command again."
    elif isinstance(original, app_commands.NoPrivateMessage):
        message = "❌ This command can only be used in a server."
    elif isinstance(original, app_commands.MissingPermissions):
        message = "❌ You don't have the required permissions for this command."
    elif isinstance(original, app_commands.BotMissingPermissions):
        message = "❌ I am missing these permissions: **" + ", ".join(original.missing_permissions) + "**"
    elif isinstance(original, app_commands.TransformerError):
        message = "❌ One of the command options has an invalid value."
    elif isinstance(original, discord.Forbidden):
        message = "❌ Discord denied that action. Please check my permissions and role hierarchy."
    elif isinstance(original, discord.HTTPException):
        message = "❌ Discord returned an error. Please try again."
    else:
        message = "❌ Something went wrong while running that command. Check the bot logs."
    await safe_send(interaction, message, ephemeral=True)


@bot.listen("on_message")
async def ticket_activity_tracker(message: discord.Message):
    if message.guild is None or message.author.bot or not isinstance(message.channel, discord.TextChannel):
        return
    topic = message.channel.topic or ""
    if not topic.startswith(TICKET_TOPIC_PREFIX):
        return
    parts = topic.split(":")
    if len(parts) < 4:
        parts.extend(["0"] * (4 - len(parts)))
    parts[3] = str(int(discord.utils.utcnow().timestamp()))
    try:
        await message.channel.edit(topic=":".join(parts), reason="Update ticket activity")
    except discord.HTTPException:
        log.warning("Could not update activity timestamp for ticket %s.", message.channel.id)

@bot.listen("on_message")
async def honeypot_on_message(message: discord.Message):
    """Kick any member who posts in the honeypot, except the server owner/co-owner."""
    if message.guild is None or message.webhook_id is not None:
        return
    if bot.user is not None and message.author.id == bot.user.id:
        return

    try:
        cfg = get_guild_config(message.guild.id)
        honeypot_channel_id = int(cfg.get("honeypot_channel_id") or 0)
    except (TypeError, ValueError):
        return
    if message.channel.id != honeypot_channel_id:
        return

    guild = message.guild
    member = message.author if isinstance(message.author, discord.Member) else guild.get_member(message.author.id)
    if member is None:
        try:
            member = await guild.fetch_member(message.author.id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            log.warning("Could not resolve honeypot sender %s (%s).", message.author, message.author.id)
            return

    # The server owner and explicitly configured bypass roles are exempt.
    if member.id == guild.owner_id:
        return
    try:
        bypass_role_ids = {int(role_id) for role_id in cfg.get("honeypot_bypass_role_ids", [])}
    except (TypeError, ValueError):
        bypass_role_ids = set()
    if any(role.id in bypass_role_ids for role in member.roles):
        return

    me = guild.me
    if me is None or not me.guild_permissions.kick_members:
        log.warning("Honeypot triggered by %s (%s), but bot lacks Kick Members.", member, member.id)
        return
    if member.top_role >= me.top_role:
        log.warning("Honeypot could not kick %s (%s): role hierarchy.", member, member.id)
        return

    # DM before kicking so the member can still receive server-member messages
    # when their privacy settings block DMs from people outside shared servers.
    dm_sent = False
    try:
        notice = discord.Embed(
            title="🚫 You've been kicked",
            description=f"You have been kicked from **{guild.name}**.",
            color=RED,
        )
        await member.send(embed=notice)
        dm_sent = True
        log.info("Sent honeypot removal DM to %s (%s).", member, member.id)
    except discord.Forbidden as exc:
        log.warning("Honeypot DM blocked for %s (%s): %s", member, member.id, exc)
    except discord.HTTPException as exc:
        log.warning("Honeypot DM failed for %s (%s): %s", member, member.id, exc)

    try:
        await member.kick(reason="Honeypot: member sent a message in the honeypot channel.")
    except discord.Forbidden:
        log.warning("Could not kick honeypot member %s (%s): permission or role hierarchy.", member, member.id)
        return
    except discord.HTTPException:
        log.exception("Failed to kick honeypot member %s (%s).", member, member.id)
        return

    # Only remove the triggering message after the kick succeeds.
    message_deleted = False
    try:
        await message.delete()
        message_deleted = True
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        log.warning("Could not delete honeypot message from %s (%s).", member, member.id)

    if not dm_sent:
        log.info("Member %s (%s) was kicked, but Discord did not allow the honeypot DM.", member, member.id)

    try:
        kicks = int(cfg.get("honeypot_kicks") or 0) + 1
    except (TypeError, ValueError):
        kicks = 1
    cfg["honeypot_kicks"] = kicks
    await asyncio.to_thread(save_config, cfg, guild.id)

    try:
        panel_id = int(cfg.get("honeypot_panel_message_id") or 0)
        panel = await message.channel.fetch_message(panel_id) if panel_id else None
        if panel is not None:
            embed = discord.Embed(
                title="🚫 DO NOT SEND MESSAGES IN THIS CHANNEL",
                description="Anyone who sends a message here will be automatically kicked.",
                color=RED,
            )
            embed.add_field(name="🪣 Kicks", value=f"**{kicks}**", inline=False)
            embed.set_footer(text="Miau Cat protection")
            embed.timestamp = discord.utils.utcnow()
            await panel.edit(embed=embed)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException, TypeError, ValueError):
        log.warning("Could not update the honeypot panel counter.")
    dm_label = "sent" if dm_sent else "blocked"
    delete_label = "deleted" if message_deleted else "delete failed"
    await send_mod_log(guild, "Honeypot kick", f"{member} ({member.id}) was kicked for posting in {message.channel.mention}. DM: {dm_label}. Trigger message: {delete_label}.", RED)

@bot.event
async def on_ready():
    log.info("Logged in as %s (ID: %s)", bot.user, bot.user.id)
    # Materialize legacy/local defaults into each guild-scoped record on first ready.
    for guild in bot.guilds:
        await asyncio.to_thread(save_config, get_guild_config(guild.id), guild.id)
    log.info("Per-server configuration ready for %d joined guild(s).", len(bot.guilds))


# =========================================================
# START
# =========================================================

def main():
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise RuntimeError("DISCORD_TOKEN is not set.")
    keep_alive()
    bot.run(token, log_handler=None)


if __name__ == "__main__":
    main()