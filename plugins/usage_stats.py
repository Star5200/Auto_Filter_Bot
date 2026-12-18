"""
Usage stats (sirf bot ADMINS ke liye)
-------------------------------------
Bot har download ko MongoDB ke `file_history` mein save karta hai (user id, file ka naam, time).
Ye plugin usi data se 3 command deta hai:

  /topusers [din]        -> sabse zyada download karne wale users (default 7 din)
  /userfiles <id> [din]  -> ek user ne kya-kya download kiya   (user ke message pe reply karke bhi chalta hai)
  /topfiles [din]        -> sabse zyada download hui movies/series

Data sirf FILE_HISTORY_DAYS (abhi 15) din tak rehta hai, usse purana apne aap hat jaata hai.
Is plugin ko koi env variable nahi chahiye.
"""
import re
import html
import asyncio
import logging
import datetime

import pytz
from pyrogram import Client, filters, enums

from info import ADMINS
from database.users_chats_db import db, FILE_HISTORY_DAYS

logger = logging.getLogger(__name__)
TZ = pytz.timezone("Asia/Kolkata")
DEFAULT_DAYS = 7

_CUT = re.compile(
    r"\b((?:19|20)\d{2}|s\d{1,2}(?:e\d{1,3})?|e\d{1,3}|season|\d{3,4}p|4k|web|webrip|webdl|hdrip|hdtc|bluray|brrip|"
    r"hdtv|nf|amzn|dvdrip|hevc|x264|x265|10bit|dual|multi)\b", re.I)


def clean_title(file_name):
    """'Ramayana.2026.EXTENDED.1080p.mkv' -> 'ramayana'"""
    t = re.sub(r"\.(mkv|mp4|avi|mov|webm|ts|zip|rar)$", "", str(file_name or ""), flags=re.I)
    t = re.sub(r"^\s*[\[(][^\])]*[\])]\s*", "", t)
    t = re.sub(r"@\w+", " ", t)
    t = re.sub(r"[\[\](){}._\-+~|,:'\"]", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    for m in _CUT.finditer(t):
        if m.start() > 2:
            t = t[:m.start()]
            break
    return t.strip().lower() or str(file_name or "file").lower()


def _days_from(args, default=DEFAULT_DAYS):
    for a in reversed(args):
        if a.isdigit() and len(a) <= 3:
            return max(1, min(int(a), FILE_HISTORY_DAYS))
    return default


def _since(days):
    return datetime.datetime.utcnow() - datetime.timedelta(days=days)


def _local(ts):
    if ts.tzinfo is None:
        ts = pytz.utc.localize(ts)
    return ts.astimezone(TZ).strftime("%d %b, %I:%M %p")


async def _name_of(uid):
    try:
        user = await db.col.find_one({"id": int(uid)})
        name = (user or {}).get("name") or str(uid)
    except Exception:
        name = str(uid)
    return html.escape(str(name))[:30]


def _user_link(uid, name):
    return f'<a href="tg://user?id={uid}">{name}</a>'


def format_top_users(rows, names, days, total, uniq):
    lines = [f"🏆 <b>TOP DOWNLOADERS</b> (last {days} din)", "",
             f"📥 Total downloads: <b>{total}</b>  |  👥 Active users: <b>{uniq}</b>", ""]
    for i, r in enumerate(rows, 1):
        uid = r["_id"]
        lines.append(
            f"{i}. {_user_link(uid, names.get(uid, uid))} (<code>{uid}</code>)\n"
            f"    ➜ <b>{r['n']}</b> downloads, {r['uniq']} alag files, last: {_local(r['last'])}")
    if not rows:
        lines.append("Is period mein koi download nahi mila.")
    return "\n".join(lines)


def format_top_files(items, days, total):
    lines = [f"🎬 <b>MOST DOWNLOADED</b> (last {days} din)", "", f"📥 Total downloads: <b>{total}</b>", ""]
    for i, (title, n, users) in enumerate(items, 1):
        lines.append(f"{i}. <b>{html.escape(title.title())[:50]}</b>\n    ➜ {n} downloads, {users} users")
    if not items:
        lines.append("Is period mein koi download nahi mila.")
    return "\n".join(lines)


@Client.on_message(filters.command("topusers") & filters.user(ADMINS))
async def top_users(client, message):
    days = _days_from(message.command[1:])
    since = _since(days)
    pipeline = [
        {"$match": {"ts": {"$gte": since}}},
        {"$group": {"_id": "$user_id", "n": {"$sum": 1}, "files": {"$addToSet": "$file_id"}, "last": {"$max": "$ts"}}},
        {"$project": {"n": 1, "last": 1, "uniq": {"$size": "$files"}}},
        {"$sort": {"n": -1}},
        {"$limit": 10},
    ]
    rows = await db.file_history.aggregate(pipeline).to_list(10)
    total = await db.file_history.count_documents({"ts": {"$gte": since}})
    uniq = len(await db.file_history.distinct("user_id", {"ts": {"$gte": since}}))
    pairs = await asyncio.gather(*[_name_of(r["_id"]) for r in rows])
    names = {r["_id"]: n for r, n in zip(rows, pairs)}
    await message.reply_text(format_top_users(rows, names, days, total, uniq),
                             parse_mode=enums.ParseMode.HTML, disable_web_page_preview=True)


@Client.on_message(filters.command("userfiles") & filters.user(ADMINS))
async def user_files(client, message):
    args = message.command[1:]
    uid = None
    if args and re.fullmatch(r"-?\d{5,}", args[0]):
        uid = int(args[0])
    elif message.reply_to_message and message.reply_to_message.from_user:
        uid = message.reply_to_message.from_user.id
    if not uid:
        return await message.reply_text("Use: <code>/userfiles USER_ID [din]</code> (ya user ke message pe reply karo)",
                                        parse_mode=enums.ParseMode.HTML)
    days = _days_from(args[1:] if args and args[0].lstrip("-").isdigit() else args)
    since = _since(days)
    docs = await db.file_history.find({"user_id": uid, "ts": {"$gte": since}}).sort("ts", -1).limit(500).to_list(500)
    name = await _name_of(uid)
    lines = [f"👤 {_user_link(uid, name)} (<code>{uid}</code>)",
             f"📥 Last {days} din mein <b>{len(docs)}</b> downloads", ""]
    for d in docs[:20]:
        lines.append(f"• {html.escape(d.get('file_name') or 'File')[:60]}\n   🕒 {_local(d['ts'])}")
    if not docs:
        lines.append("Is period mein is user ka koi download nahi mila.")
    elif len(docs) > 20:
        lines.append(f"\n… aur {len(docs) - 20} downloads")
    await message.reply_text("\n".join(lines), parse_mode=enums.ParseMode.HTML, disable_web_page_preview=True)


@Client.on_message(filters.command("topfiles") & filters.user(ADMINS))
async def top_files(client, message):
    days = _days_from(message.command[1:])
    since = _since(days)
    pipeline = [
        {"$match": {"ts": {"$gte": since}}},
        {"$group": {"_id": "$file_name", "n": {"$sum": 1}, "users": {"$addToSet": "$user_id"}}},
        {"$limit": 5000},
    ]
    rows = await db.file_history.aggregate(pipeline).to_list(5000)
    total = await db.file_history.count_documents({"ts": {"$gte": since}})
    merged = {}
    for r in rows:  # alag-alag quality ki files ko ek movie/series mein jod do
        t = clean_title(r["_id"])
        m = merged.setdefault(t, {"n": 0, "users": set()})
        m["n"] += r["n"]
        m["users"].update(r["users"])
    items = sorted(((t, m["n"], len(m["users"])) for t, m in merged.items()), key=lambda x: -x[1])[:10]
    await message.reply_text(format_top_files(items, days, total), parse_mode=enums.ParseMode.HTML)
