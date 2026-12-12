"""Persistent PostgreSQL-backed giveaways for Ali's ADM House bot."""
import asyncio
import logging
import os
import random
import re
from datetime import timedelta

import discord
import psycopg
from psycopg.types.json import Jsonb
from discord import app_commands
from discord.ext import tasks

log = logging.getLogger("alibot.giveaways")


def db():
    return psycopg.connect(os.getenv("DATABASE_URL"), connect_timeout=10)


def init_db():
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS bot_giveaways (
            message_id BIGINT PRIMARY KEY, guild_id BIGINT NOT NULL,
            channel_id BIGINT NOT NULL, prize TEXT NOT NULL, host_id BIGINT NOT NULL,
            winner_count INTEGER NOT NULL DEFAULT 1, ends_at TIMESTAMPTZ NOT NULL,
            ended BOOLEAN NOT NULL DEFAULT FALSE,
            winner_ids JSONB NOT NULL DEFAULT '[]'::jsonb)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS bot_giveaway_entries (
            message_id BIGINT NOT NULL REFERENCES bot_giveaways(message_id) ON DELETE CASCADE,
            user_id BIGINT NOT NULL, entered_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY(message_id,user_id))""")


def create_row(mid, gid, cid, prize, host, winners, ends):
    with db() as conn:
        conn.execute("""INSERT INTO bot_giveaways
            (message_id,guild_id,channel_id,prize,host_id,winner_count,ends_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            (mid,gid,cid,prize,host,winners,ends))


def get_row(mid):
    with db() as conn:
        return conn.execute("""SELECT message_id,guild_id,channel_id,prize,host_id,
            winner_count,ends_at,ended,winner_ids FROM bot_giveaways WHERE message_id=%s""",
            (mid,)).fetchone()


def enter_row(mid, uid):
    with db() as conn:
        row = conn.execute("SELECT ended,ends_at FROM bot_giveaways WHERE message_id=%s", (mid,)).fetchone()
        if not row:
            return "missing", 0
        if row[0] or row[1] <= discord.utils.utcnow():
            return "ended", 0
        inserted = conn.execute("""INSERT INTO bot_giveaway_entries(message_id,user_id)
            VALUES(%s,%s) ON CONFLICT DO NOTHING RETURNING user_id""", (mid,uid)).fetchone()
        count = conn.execute("SELECT COUNT(*) FROM bot_giveaway_entries WHERE message_id=%s", (mid,)).fetchone()[0]
        return ("joined" if inserted else "already"), count


def entry_count(mid):
    with db() as conn:
        return conn.execute("SELECT COUNT(*) FROM bot_giveaway_entries WHERE message_id=%s", (mid,)).fetchone()[0]


def due_rows():
    with db() as conn:
        return conn.execute("SELECT message_id,guild_id,channel_id FROM bot_giveaways WHERE ended=FALSE AND ends_at<=NOW()").fetchall()


def active_rows(gid):
    with db() as conn:
        return conn.execute("""SELECT message_id,channel_id,prize,ends_at,winner_count,host_id
            FROM bot_giveaways WHERE guild_id=%s AND ended=FALSE ORDER BY ends_at""", (gid,)).fetchall()


def draw(mid, reroll=False):
    with db() as conn:
        with conn.transaction():
            row = conn.execute("SELECT ended,winner_count,winner_ids FROM bot_giveaways WHERE message_id=%s FOR UPDATE", (mid,)).fetchone()
            if not row:
                return "missing", []
            ended, count, old = row
            if ended and not reroll:
                return "ended", list(old or [])
            if not ended and reroll:
                return "active", []
            excluded = set(int(x) for x in (old or [])) if reroll else set()
            users = [int(r[0]) for r in conn.execute(
                "SELECT user_id FROM bot_giveaway_entries WHERE message_id=%s", (mid,)).fetchall()
                if int(r[0]) not in excluded]
            winners = random.SystemRandom().sample(users, min(count, len(users)))
            if reroll and not winners:
                return "empty", []
            saved_winners = list(old or []) + winners if reroll else winners
            conn.execute("UPDATE bot_giveaways SET ended=TRUE,winner_ids=%s WHERE message_id=%s",
                         (Jsonb(saved_winners),mid))
            return ("drawn" if winners else "empty"), winners


def parse_duration(value):
    match = re.fullmatch(r"\s*(\d+)\s*([smhd])\s*", value.lower())
    if not match:
        return None
    seconds = int(match.group(1)) * {"s":1,"m":60,"h":3600,"d":86400}[match.group(2)]
    return timedelta(seconds=seconds) if 60 <= seconds <= 30*86400 else None


def embed_for(prize, host, winners, ends, entries, ended=False, winner_ids=None, member_count=None):
    if ended:
        embed = discord.Embed(
            title="🎊 GIVEAWAY ENDED 🎊",
            description=f"**{prize}**",
            color=discord.Color.from_rgb(176, 151, 166),
            timestamp=discord.utils.utcnow(),
        )
        mentions = ", ".join(f"<@{uid}>" for uid in (winner_ids or [])) or "No eligible entries."
        embed.add_field(name="🏆 Winners", value=mentions, inline=False)
        embed.add_field(name="👑 Hosted by", value=f"<@{host}>", inline=False)
        embed.add_field(name="⏰ Ended at", value=discord.utils.format_dt(discord.utils.utcnow(), style="f"), inline=False)
        if member_count is not None:
            embed.add_field(name="👥 Server Members", value=f"{member_count:,}", inline=True)
        embed.set_footer(text=f"Miau Cat • {entries} participant(s)")
    else:
        embed = discord.Embed(
            title="🎉 GIVEAWAY 🎉",
            description=f"**{prize}**\n\nReact with the button below to enter!",
            color=discord.Color.from_rgb(255, 143, 194),
            timestamp=ends,
        )
        embed.add_field(name="👑 Hosted by", value=f"<@{host}>", inline=True)
        embed.add_field(name="🏆 Winners", value=f"**{winners}**", inline=True)
        embed.add_field(name="👥 Entries", value=f"**{entries}**", inline=True)
        if member_count is not None:
            embed.add_field(name="🏠 Server Members", value=f"**{member_count:,}**", inline=True)
        embed.add_field(
            name="⏳ Ends",
            value=f"{discord.utils.format_dt(ends, style='R')} • {discord.utils.format_dt(ends, style='f')}",
            inline=False,
        )
        embed.set_footer(text="Miau Cat • Everyone can participate • One entry per member")
    embed.set_author(name="Miau Cat Giveaway")
    return embed


def winner_announcement_embed(prize, host, winners, message_id):
    mentions = ", ".join(f"<@{uid}>" for uid in winners) or "No eligible entries."
    embed = discord.Embed(
        description=(
            f"{mentions} won the giveaway for **{prize}**!"
            if winners else f"The giveaway for **{prize}** ended with no eligible entries."
        ),
        color=discord.Color.from_rgb(255, 143, 194),
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(name="• Hosted by", value=f"<@{host}>", inline=False)
    embed.add_field(name="• Reroll Command", value=f"/reroll message_id:{message_id}", inline=False)
    embed.set_footer(text="Miau Cat • Congratulations to the winner(s)!")
    return embed


def winner_ping_content(winners):
    return " ".join(f"<@{uid}>" for uid in winners)


class GiveawayView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Enter Giveaway", emoji="🎉", style=discord.ButtonStyle.success,
                       custom_id="ali_adm_giveaway_enter")
    async def enter(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.guild is None or interaction.message is None:
            return await interaction.response.send_message("This button only works in the server.", ephemeral=True)
        if interaction.user.bot:
            return await interaction.response.send_message("Bots cannot enter giveaways.", ephemeral=True)
        try:
            status, count = await asyncio.to_thread(enter_row, interaction.message.id, interaction.user.id)
        except Exception:
            log.exception("Giveaway entry failed")
            return await interaction.response.send_message("I couldn't save your entry. Try again later.", ephemeral=True)
        messages = {
            "joined": f"🎉 You're entered! Current entries: **{count}**.",
            "already": f"You're already entered in this giveaway. Current entries: **{count}**.",
            "ended": "This giveaway has already ended.",
            "missing": "I couldn't find this giveaway."
        }
        await interaction.response.send_message(messages[status], ephemeral=True)

        # Keep the public giveaway embed's Entries field live after every click.
        if status in ("joined", "already"):
            try:
                row = await asyncio.to_thread(get_row, interaction.message.id)
                if row and not row[7]:
                    latest_count = await asyncio.to_thread(entry_count, interaction.message.id)
                    updated_embed = embed_for(
                        row[3], row[4], row[5], row[6], latest_count,
                        member_count=interaction.guild.member_count if interaction.guild else None,
                    )
                    await interaction.message.edit(embed=updated_embed, view=self)
            except discord.HTTPException:
                log.exception("Could not refresh giveaway entry counter for %s", interaction.message.id)
            except Exception:
                log.exception("Could not load giveaway entry counter for %s", interaction.message.id)


async def setup_giveaways(bot, is_staff):
    if not os.getenv("DATABASE_URL"):
        raise RuntimeError("DATABASE_URL is required for giveaways.")
    await asyncio.to_thread(init_db)
    view = GiveawayView()
    bot.add_view(view)

    async def finish(mid, cid):
        row = await asyncio.to_thread(get_row, mid)
        if not row or row[7]:
            return
        _, gid, _, prize, host, winner_count, ends, _, _ = row
        status, winners = await asyncio.to_thread(draw, mid, False)
        channel = bot.get_channel(cid)
        if channel is None:
            try:
                channel = await bot.fetch_channel(cid)
            except discord.HTTPException:
                return
        try:
            message = await channel.fetch_message(mid)
            count = await asyncio.to_thread(entry_count, mid)
            guild = bot.get_guild(gid)
            await message.edit(embed=embed_for(
                prize, host, winner_count, ends, count, True, winners,
                member_count=guild.member_count if guild else None,
            ), view=None)
        except discord.NotFound:
            log.warning("Giveaway message %s was deleted.", mid)
            return
        await channel.send(
            content=winner_ping_content(winners) if winners else None,
            embed=winner_announcement_embed(prize, host, winners, mid),
            allowed_mentions=discord.AllowedMentions(users=True),
        )

    @tasks.loop(seconds=15)
    async def worker():
        try:
            for mid, gid, cid in await asyncio.to_thread(due_rows):
                await finish(mid,cid)
        except Exception:
            log.exception("Giveaway timer worker failed")

    worker.start()

    @bot.tree.command(name="giveaway", description="Start a giveaway; everyone can enter.")
    @app_commands.guild_only()
    @app_commands.describe(prize="Giveaway prize", duration="10m, 2h, 1d (1 minute to 30 days)",
                           winners="Number of winners", channel="Giveaway channel (optional)")
    async def giveaway(interaction: discord.Interaction, prize: app_commands.Range[str,1,200],
                       duration: str, winners: app_commands.Range[int,1,10]=1,
                       channel: discord.TextChannel=None):
        if not is_staff(interaction):
            return await interaction.response.send_message("Only staff can start giveaways.", ephemeral=True)
        delta = parse_duration(duration)
        if delta is None:
            return await interaction.response.send_message("Use 10m, 2h, or 1d. Minimum 1 minute; maximum 30 days.", ephemeral=True)
        target = channel or interaction.channel
        perms = target.permissions_for(interaction.guild.me)
        if not all((perms.view_channel,perms.send_messages,perms.embed_links,perms.read_message_history)):
            return await interaction.response.send_message("I need View Channel, Send Messages, Embed Links, and Read Message History there.", ephemeral=True)
        ends = discord.utils.utcnow()+delta
        try:
            message = await target.send(embed=embed_for(
                prize.strip(), interaction.user.id, winners, ends, 0,
                member_count=interaction.guild.member_count,
            ), view=view)
            await asyncio.to_thread(create_row,message.id,interaction.guild.id,target.id,prize.strip(),interaction.user.id,winners,ends)
        except Exception:
            log.exception("Could not create giveaway")
            try:
                if "message" in locals():
                    await message.delete()
            except discord.HTTPException:
                pass
            return await interaction.response.send_message("I couldn't create the giveaway. Check PostgreSQL and channel permissions.",ephemeral=True)
        await interaction.response.send_message(f"Giveaway posted in {target.mention}. Hosted by you.",ephemeral=True)

    @bot.tree.command(name="endgiveaway", description="End a giveaway early using its message ID.")
    @app_commands.guild_only()
    async def endgiveaway(interaction: discord.Interaction, message_id: str):
        if not is_staff(interaction):
            return await interaction.response.send_message("Only staff can end giveaways.",ephemeral=True)
        try:
            mid=int(message_id)
        except ValueError:
            return await interaction.response.send_message("Enter a valid message ID.",ephemeral=True)
        row=await asyncio.to_thread(get_row,mid)
        if not row or row[1]!=interaction.guild.id:
            return await interaction.response.send_message("Giveaway not found in this server.",ephemeral=True)
        if row[7]:
            return await interaction.response.send_message("That giveaway has already ended.",ephemeral=True)
        await interaction.response.send_message("Ending giveaway…",ephemeral=True)
        await finish(mid,row[2])

    @bot.tree.command(name="reroll", description="Pick new winner(s) for an ended giveaway.")
    @app_commands.guild_only()
    async def reroll(interaction: discord.Interaction, message_id: str):
        if not is_staff(interaction):
            return await interaction.response.send_message("Only staff can reroll giveaways.",ephemeral=True)
        try:
            mid=int(message_id)
        except ValueError:
            return await interaction.response.send_message("Enter a valid message ID.",ephemeral=True)
        row=await asyncio.to_thread(get_row,mid)
        if not row or row[1]!=interaction.guild.id:
            return await interaction.response.send_message("Giveaway not found in this server.",ephemeral=True)
        if not row[7]:
            return await interaction.response.send_message("End the giveaway before rerolling.",ephemeral=True)
        status,winners=await asyncio.to_thread(draw,mid,True)
        if status=="empty":
            return await interaction.response.send_message("No remaining entrants to reroll.",ephemeral=True)
        channel=bot.get_channel(row[2]) or await bot.fetch_channel(row[2])
        message=await channel.fetch_message(mid)
        count=await asyncio.to_thread(entry_count,mid)
        await message.edit(embed=embed_for(
            row[3], row[4], row[5], row[6], count, True, winners,
            member_count=interaction.guild.member_count,
        ), view=None)
        await channel.send(
            content=winner_ping_content(winners),
            embed=winner_announcement_embed(row[3], row[4], winners, mid),
            allowed_mentions=discord.AllowedMentions(users=True),
        )
        await interaction.response.send_message("Giveaway rerolled.",ephemeral=True)

    @bot.tree.command(name="giveawaylist", description="List active giveaways in this server.")
    @app_commands.guild_only()
    async def giveawaylist(interaction: discord.Interaction):
        if not is_staff(interaction):
            return await interaction.response.send_message("Only staff can view the giveaway list.",ephemeral=True)
        rows=await asyncio.to_thread(active_rows,interaction.guild.id)
        if not rows:
            return await interaction.response.send_message("There are no active giveaways.",ephemeral=True)
        lines=[f"• **{prize}** — <#{cid}> — {discord.utils.format_dt(ends,style='R')} — host <@{host}> — {mid} ({count} winner(s))"
               for mid,cid,prize,ends,count,host in rows[:20]]
        await interaction.response.send_message("\n".join(lines),ephemeral=True)

    return worker
