import os
import sqlite3
import asyncio
import logging
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv
from telegram import Update, ChatMember
from telegram.error import Forbidden
from telegram.ext import (
    Application, CommandHandler, ChatMemberHandler, ContextTypes,
)

load_dotenv()

BOT_TOKEN = os.environ["BOT_TOKEN"]
OWNER_IDS = {int(x) for x in os.environ["OWNER_IDS"].split(",") if x.strip()}
DB_PATH = os.environ.get("DB_PATH", "data/bot.db")
IST = timezone(timedelta(hours=5, minutes=30))

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("vaultbot")


# ---------- storage ----------

@contextmanager
def conn():
    c = sqlite3.connect(DB_PATH)
    c.row_factory = sqlite3.Row
    try:
        yield c
        c.commit()
    finally:
        c.close()


def init_db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    with conn() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS chats (
            chat_id  INTEGER PRIMARY KEY,
            title    TEXT,
            type     TEXT,
            added_at TEXT,
            active   INTEGER DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS snapshots (
            chat_id INTEGER,
            day     TEXT,
            members INTEGER,
            PRIMARY KEY (chat_id, day)
        );
        CREATE TABLE IF NOT EXISTS invite_links (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id      INTEGER,
            link         TEXT,
            join_request INTEGER,
            name         TEXT,
            created_at   TEXT
        );
        """)


def now_iso():
    return datetime.now(IST).isoformat(timespec="seconds")


def today_str():
    return datetime.now(IST).date().isoformat()


def deactivate(chat_id):
    with conn() as c:
        c.execute("UPDATE chats SET active=0 WHERE chat_id=?", (chat_id,))


def count_on(c, chat_id, day):
    row = c.execute(
        "SELECT members FROM snapshots WHERE chat_id=? AND day=?",
        (chat_id, day),
    ).fetchone()
    return row["members"] if row else None


# ---------- access ----------

def owner_only(fn):
    async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        if user is None or user.id not in OWNER_IDS:
            return
        return await fn(update, ctx)
    return wrapper


# ---------- tracking groups the bot is in ----------

async def track_chat(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    status = update.my_chat_member.new_chat_member.status
    active = 1 if status in (
        ChatMember.MEMBER, ChatMember.ADMINISTRATOR, ChatMember.OWNER
    ) else 0
    with conn() as c:
        c.execute(
            """INSERT INTO chats (chat_id, title, type, added_at, active)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(chat_id) DO UPDATE SET
                 title=excluded.title, active=excluded.active""",
            (chat.id, chat.title, chat.type, now_iso(), active),
        )
    log.info("chat %s (%s) active=%s", chat.id, chat.title, active)


# ---------- member count snapshots ----------

async def refresh_counts(bot):
    today = today_str()
    with conn() as c:
        chats = [r["chat_id"] for r in c.execute(
            "SELECT chat_id FROM chats WHERE active=1")]
    for cid in chats:
        try:
            n = await bot.get_chat_member_count(cid)
        except Forbidden:
            deactivate(cid)
            continue
        except Exception as e:
            log.warning("count failed for %s: %s", cid, e)
            continue
        with conn() as c:
            c.execute(
                """INSERT INTO snapshots (chat_id, day, members) VALUES (?, ?, ?)
                   ON CONFLICT(chat_id, day) DO UPDATE SET members=excluded.members""",
                (cid, today, n),
            )


async def snapshot_job(ctx: ContextTypes.DEFAULT_TYPE):
    await refresh_counts(ctx.bot)


# ---------- commands ----------

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user and update.effective_user.id in OWNER_IDS:
        await update.message.reply_text(
            "VaultGC Manager ready.\n"
            "/groups - list groups\n"
            "/stats - growth stats\n"
            "/broadcast <text> - sab groups mein bhejo\n"
            "/send <chat_id> <text> - ek group mein bhejo\n"
            "/invite <chat_id> [req] [naam] - invite link banao\n"
            "/invites <chat_id> - saved links dekho"
        )


@owner_only
async def cmd_groups(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    with conn() as c:
        rows = c.execute(
            "SELECT chat_id, title, active FROM chats ORDER BY added_at"
        ).fetchall()
    if not rows:
        return await update.message.reply_text("Koi group nahi mila. Bot ko group mein admin banao.")
    lines = [
        f"{'ON ' if r['active'] else 'OFF'} {r['title']}  [{r['chat_id']}]"
        for r in rows
    ]
    await update.message.reply_text("\n".join(lines))


@owner_only
async def cmd_stats(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await refresh_counts(ctx.bot)
    today = datetime.now(IST).date()
    yday = (today - timedelta(days=1)).isoformat()
    week = (today - timedelta(days=7)).isoformat()
    t = today.isoformat()

    with conn() as c:
        chats = c.execute(
            "SELECT chat_id, title FROM chats WHERE active=1 ORDER BY title"
        ).fetchall()
        lines = []
        tot_now = tot_d1 = tot_d7 = 0
        for ch in chats:
            now = count_on(c, ch["chat_id"], t) or 0
            d1 = count_on(c, ch["chat_id"], yday)
            d7 = count_on(c, ch["chat_id"], week)
            d1_delta = now - d1 if d1 is not None else 0
            d7_delta = now - d7 if d7 is not None else 0
            tot_now += now
            tot_d1 += d1_delta
            tot_d7 += d7_delta
            lines.append(
                f"{ch['title']}: {now} members | 1d {d1_delta:+d} | 7d {d7_delta:+d}"
            )

    if not lines:
        return await update.message.reply_text("Active group nahi hai.")
    header = f"Total: {tot_now} members | 1d {tot_d1:+d} | 7d {tot_d7:+d}\n\n"
    await update.message.reply_text(header + "\n".join(lines))


@owner_only
async def cmd_broadcast(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = " ".join(ctx.args)
    if not text:
        return await update.message.reply_text("Usage: /broadcast <text>")
    with conn() as c:
        ids = [r["chat_id"] for r in c.execute(
            "SELECT chat_id FROM chats WHERE active=1")]
    ok = fail = 0
    for cid in ids:
        try:
            await ctx.bot.send_message(cid, text)
            ok += 1
        except Forbidden:
            deactivate(cid)
            fail += 1
        except Exception as e:
            log.warning("broadcast to %s failed: %s", cid, e)
            fail += 1
        await asyncio.sleep(0.05)  # Telegram rate limit se bachne ke liye
    await update.message.reply_text(f"Broadcast done. OK: {ok}, Fail: {fail}")


@owner_only
async def cmd_send(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if len(ctx.args) < 2:
        return await update.message.reply_text("Usage: /send <chat_id> <text>")
    try:
        cid = int(ctx.args[0])
    except ValueError:
        return await update.message.reply_text("chat_id number hona chahiye.")
    text = " ".join(ctx.args[1:])
    try:
        await ctx.bot.send_message(cid, text)
        await update.message.reply_text("Sent.")
    except Exception as e:
        await update.message.reply_text(f"Failed: {e}")


@owner_only
async def cmd_invite(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.args:
        return await update.message.reply_text(
            "Usage: /invite <chat_id> [req] [naam]\n"
            "req = join request wala link"
        )
    try:
        cid = int(ctx.args[0])
    except ValueError:
        return await update.message.reply_text("chat_id number hona chahiye.")
    req = len(ctx.args) > 1 and ctx.args[1].lower() == "req"
    name_parts = ctx.args[2:] if req else ctx.args[1:]
    name = " ".join(name_parts)[:32] or None
    try:
        link = await ctx.bot.create_chat_invite_link(
            chat_id=cid, creates_join_request=req, name=name,
        )
    except Exception as e:
        return await update.message.reply_text(f"Link nahi bana: {e}")
    with conn() as c:
        c.execute(
            """INSERT INTO invite_links (chat_id, link, join_request, name, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (cid, link.invite_link, int(req), name, now_iso()),
        )
    kind = "join-request" if req else "normal"
    await update.message.reply_text(f"{kind} link:\n{link.invite_link}")


@owner_only
async def cmd_invites(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.args:
        return await update.message.reply_text("Usage: /invites <chat_id>")
    with conn() as c:
        rows = c.execute(
            "SELECT link, join_request, name, created_at FROM invite_links "
            "WHERE chat_id=? ORDER BY id DESC LIMIT 20",
            (int(ctx.args[0]),),
        ).fetchall()
    if not rows:
        return await update.message.reply_text("Koi saved link nahi.")
    lines = [
        f"[{'REQ' if r['join_request'] else 'NORM'}] {r['name'] or '-'} "
        f"({r['created_at']})\n{r['link']}"
        for r in rows
    ]
    await update.message.reply_text("\n\n".join(lines))


# ---------- main ----------

def main():
    init_db()
    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(ChatMemberHandler(track_chat, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("groups", cmd_groups))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("broadcast", cmd_broadcast))
    app.add_handler(CommandHandler("send", cmd_send))
    app.add_handler(CommandHandler("invite", cmd_invite))
    app.add_handler(CommandHandler("invites", cmd_invites))

    # har ghante member count save hota hai
    app.job_queue.run_repeating(snapshot_job, interval=3600, first=60)

    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
