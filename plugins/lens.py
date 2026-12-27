"""
Lens plugin
-----------
Sirf LENS_CHANNELS mein bheji gayi files par kaam karta hai:
  1. File ke pehle kuch MB scan karta hai (MediaInfo) -> audio languages nikalta hai
  2. Wahi file bot khud wapis bhejta hai (file_id se copy, re-upload nahi hota -> instant)
     caption ke neeche quote mein:  🔊 #Korean, #English
  3. (optional) original message delete kar deta hai

Render env vars:
  LENS_CHANNELS         = -100xxxxxxxxxx            (space se alag karke kai chat bhi de sakte ho)
  LENS_DELETE_ORIGINAL  = False                     (True = original file delete karke sirf bot wali rakhe)
  LENS_SCAN_CHUNKS      = 6                         (shuru ke kitne MB scan karne hain, 1 chunk = 1 MB)
  LENS_TAIL_CHUNKS      = 8                         (language na mile toh aakhri kitne MB bhi scan karne hain)
  LENS_SHOW_UNKNOWN     = True                      (kuch bhi detect na ho toh #Unknown dikhao)

Note: LENS_CHANNELS wali chat ko CHANNELS (indexing) mein mat daalna.
"""
import asyncio
import heapq
import html
import itertools
import logging
import os
import re
import tempfile
import time
import uuid
from collections import defaultdict, deque

import aiofiles
from pymediainfo import MediaInfo
from pyrogram import Client, enums, filters
from pyrogram.errors import FloodWait

from utils import detect_langs

logger = logging.getLogger(__name__)


def _env_list(name):
    out = []
    for x in os.environ.get(name, "").replace(",", " ").split():
        out.append(int(x) if re.fullmatch(r"-?\d+", x) else x)
    return out


LENS_CHANNELS = _env_list("LENS_CHANNELS")
DELETE_ORIGINAL = os.environ.get("LENS_DELETE_ORIGINAL", "False").strip().lower() in ("true", "1", "yes")
SCAN_CHUNKS = max(2, int(os.environ.get("LENS_SCAN_CHUNKS", "6") or 6))
SCAN_TIMEOUT = 45

# ISO 639-1 / 639-2 codes (MediaInfo inhi mein language deta hai)
_LANGS = {
    "Hindi": "hi hin", "English": "en eng", "Tamil": "ta tam", "Telugu": "te tel",
    "Malayalam": "ml mal", "Kannada": "kn kan", "Bengali": "bn ben", "Marathi": "mr mar",
    "Punjabi": "pa pan pun", "Gujarati": "gu guj", "Urdu": "ur urd", "Odia": "or ori",
    "Assamese": "as asm", "Bhojpuri": "bho", "Nepali": "ne nep",
    "Korean": "ko kor", "Japanese": "ja jpn jap", "Chinese": "zh zho chi cmn yue",
    "Thai": "th tha", "Indonesian": "id ind", "Malay": "ms msa may", "Vietnamese": "vi vie",
    "Filipino": "fil tl tgl", "Spanish": "es spa", "French": "fr fra fre",
    "German": "de deu ger", "Italian": "it ita", "Portuguese": "pt por", "Russian": "ru rus",
    "Turkish": "tr tur", "Arabic": "ar ara", "Persian": "fa fas per", "Hebrew": "he heb",
    "Polish": "pl pol", "Dutch": "nl nld dut", "Swedish": "sv swe",
}
LANG_BY_CODE = {}
for _name, _codes in _LANGS.items():
    LANG_BY_CODE[_name.lower()] = _name
    for _c in _codes.split():
        LANG_BY_CODE[_c] = _name


# Duniya ki zyadatar languages (ISO 639-1). MediaInfo ke tag mein jo bhi code aaye, uska naam yahan se milta hai.
_ISO1 = """aa Afar|ab Abkhazian|af Afrikaans|ak Akan|am Amharic|an Aragonese|ar Arabic|as Assamese|av Avaric|ay Aymara|
az Azerbaijani|ba Bashkir|be Belarusian|bg Bulgarian|bi Bislama|bm Bambara|bn Bengali|bo Tibetan|br Breton|bs Bosnian|
ca Catalan|ce Chechen|ch Chamorro|co Corsican|cs Czech|cv Chuvash|cy Welsh|da Danish|de German|dv Dhivehi|dz Dzongkha|
ee Ewe|el Greek|en English|eo Esperanto|es Spanish|et Estonian|eu Basque|fa Persian|ff Fulah|fi Finnish|fj Fijian|
fo Faroese|fr French|fy Frisian|ga Irish|gd Gaelic|gl Galician|gn Guarani|gu Gujarati|gv Manx|ha Hausa|he Hebrew|
hi Hindi|hr Croatian|ht Haitian|hu Hungarian|hy Armenian|id Indonesian|ig Igbo|is Icelandic|it Italian|iu Inuktitut|
ja Japanese|jv Javanese|ka Georgian|kg Kongo|ki Kikuyu|kk Kazakh|kl Kalaallisut|km Khmer|kn Kannada|ko Korean|
ks Kashmiri|ku Kurdish|kw Cornish|ky Kyrgyz|la Latin|lb Luxembourgish|lg Ganda|li Limburgish|ln Lingala|lo Lao|
lt Lithuanian|lv Latvian|mg Malagasy|mi Maori|mk Macedonian|ml Malayalam|mn Mongolian|mr Marathi|ms Malay|mt Maltese|
my Burmese|nb Norwegian|ne Nepali|nl Dutch|nn Norwegian|no Norwegian|ny Chichewa|oc Occitan|om Oromo|or Odia|
os Ossetian|pa Punjabi|pi Pali|pl Polish|ps Pashto|pt Portuguese|qu Quechua|rm Romansh|ro Romanian|ru Russian|
rw Kinyarwanda|sa Sanskrit|sc Sardinian|sd Sindhi|se Sami|si Sinhala|sk Slovak|sl Slovenian|sm Samoan|sn Shona|
so Somali|sq Albanian|sr Serbian|st Sotho|su Sundanese|sv Swedish|sw Swahili|ta Tamil|te Telugu|tg Tajik|th Thai|
ti Tigrinya|tk Turkmen|tl Filipino|tn Tswana|to Tongan|tr Turkish|tt Tatar|tw Twi|ug Uyghur|uk Ukrainian|ur Urdu|
uz Uzbek|ve Venda|vi Vietnamese|wo Wolof|xh Xhosa|yi Yiddish|yo Yoruba|zh Chinese|zu Zulu"""
_TITLE_SKIP = {"ewe", "lao", "twi", "manx", "latin", "pali", "irish", "basque", "sami", "kongo", "ganda", "venda", "tongan"}
for _item in _ISO1.replace("\n", "").split("|"):
    _c, _n = _item.strip().split(" ", 1)
    LANG_BY_CODE.setdefault(_c, _n)
    LANG_BY_CODE.setdefault(_n.lower(), _n)
_TITLE_NAMES = {n.lower(): n for n in set(LANG_BY_CODE.values()) if n.lower() not in _TITLE_SKIP}

_flood_until = 0.0
_own_ids = deque(maxlen=1000)
_queues = defaultdict(list)   # chat_id -> heap of (message.id, n, message)
_workers = {}
_counter = itertools.count()
COLLECT_DELAY = 1.5


def _lang_of_track(track):
    """MediaInfo audio track -> language name (ya None agar pata na chale)."""
    cands = [str(track.language or "")]
    cands += [str(o) for o in (getattr(track, "other_language", None) or [])]
    for c in cands:
        c = re.split(r"[-_ ]", c.strip().lower())[0]
        if c in LANG_BY_CODE:
            return LANG_BY_CODE[c]
    # language "und" ho toh track ka title / naam try karo (e.g. "Hindi 5.1", "Telugu - Original")
    titles = [str(track.title or "")] + [str(t) for t in (getattr(track, "other_title", None) or [])]
    for t in titles:
        for w in re.findall(r"[a-z]+", t.lower()):
            if w in _TITLE_NAMES:
                return _TITLE_NAMES[w]
        found = [n for n in detect_langs(t) if n != "Dual Audio"]
        if found:
            return found[0]
    other = getattr(track, "other_language", None)
    if other and str(track.language or "und").lower() != "und":
        name = re.sub(r"[^A-Za-z]", "", str(other[0]))
        if name:
            return name.capitalize()
    return None


CHUNK = 1024 * 1024
TAIL_CHUNKS = max(2, int(os.environ.get("LENS_TAIL_CHUNKS", "8") or 8))
SHOW_UNKNOWN = os.environ.get("LENS_SHOW_UNKNOWN", "True").strip().lower() in ("true", "1", "yes")

# file name / caption ke liye: sirf poore naam aur safe 3-letter codes (2-letter codes se galat match hota hai)
_TEXT_TOKENS = {n.lower(): n for n in _LANGS}
for _name, _codes in _LANGS.items():
    for _c in _codes.split():
        if len(_c) == 3 and _c not in ("may", "per", "ind", "ita", "pol", "ara", "fil", "spa", "dut", "swe", "ori", "asm", "mar", "ben"):
            _TEXT_TOKENS[_c] = _name
_TEXT_TOKENS.update({"cht": "Chinese", "chs": "Chinese", "mandarin": "Chinese", "cantonese": "Chinese",
                     "tagalog": "Filipino", "farsi": "Persian", "panjabi": "Punjabi", "oriya": "Odia"})


def detect_in_text(text):
    """File name / caption mein se languages (aane ke order mein)."""
    words = re.findall(r"[a-z]+", str(text or "").lower())
    out = []
    for w in words:
        n = _TEXT_TOKENS.get(w)
        if n and n not in out:
            out.append(n)
    return out


def _read_langs(info):
    """-> (languages, unresolved_audio_tracks, audio_track_count)"""
    langs, unresolved, count = [], 0, 0
    for t in info.tracks:
        if (t.track_type or "").lower() != "audio":
            continue
        count += 1
        name = _lang_of_track(t)
        if name:
            if name not in langs:
                langs.append(name)
        else:
            unresolved += 1
            logger.info("Lens: audio track ki language nahi mili -> language=%r title=%r other_language=%r format=%r",
                        getattr(t, "language", None), getattr(t, "title", None),
                        getattr(t, "other_language", None), getattr(t, "format", None))
    return langs, unresolved, count


async def scan_audio_languages(client, message, media):
    """
    Pehle file ke shuru ke SCAN_CHUNKS MB scan karta hai (MKV ka header yahin hota hai).
    Agar audio track na mile ya kisi track ki language 'und' ho (MP4 ka moov aksar file ke END mein
    hota hai), toh file ke aakhri TAIL_CHUNKS MB bhi padhta hai aur sparse temp file banakar dobara parse karta hai.
    Returns (languages, unresolved_tracks, audio_track_count)
    """
    global _flood_until
    if time.time() < _flood_until:
        return [], 0, 0
    total = int(getattr(media, "file_size", 0) or 0)
    path = os.path.join(tempfile.gettempdir(), f"lens_{uuid.uuid4().hex}.tmp")

    async def _run():
        async with aiofiles.open(path, "wb") as f:
            async for chunk in client.stream_media(message, limit=SCAN_CHUNKS):
                await f.write(chunk)
        res = _read_langs(await asyncio.to_thread(MediaInfo.parse, path))

        need_tail = (res[2] == 0 or res[1] > 0) and total > (SCAN_CHUNKS + TAIL_CHUNKS) * CHUNK
        if need_tail:
            first_tail = (total + CHUNK - 1) // CHUNK - TAIL_CHUNKS
            async with aiofiles.open(path, "r+b") as f:
                await f.seek(first_tail * CHUNK)
                async for chunk in client.stream_media(message, limit=TAIL_CHUNKS, offset=first_tail):
                    await f.write(chunk)
            os.truncate(path, total)  # sparse: disk par sirf ~14 MB lagta hai
            res2 = _read_langs(await asyncio.to_thread(MediaInfo.parse, path))
            if res2[2] > 0 and (res[2] == 0 or res2[1] < res[1] or len(res2[0]) > len(res[0])):
                res = res2
        return res

    try:
        return await asyncio.wait_for(_run(), timeout=SCAN_TIMEOUT)
    except FloodWait as e:
        _flood_until = time.time() + e.value
        logger.warning("Lens scan FloodWait %ss - filename se language nikalenge", e.value)
    except Exception as e:
        logger.warning("Lens scan failed: %s", e)
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    return [], 0, 0


def _hashtags(langs):
    tags = []
    for n in langs:
        tag = "#" + re.sub(r"[^0-9A-Za-z]", "", n)
        if len(tag) > 1 and tag not in tags:
            tags.append(tag)
    return ", ".join(tags)


_NATIVE = ["हिन्दी", "हिंदी", "தமிழ்", "తెలుగు", "മലയാളം", "ಕನ್ನಡ", "বাংলা", "मराठी", "ਪੰਜਾਬੀ", "ગુજરાતી",
           "اردو", "日本語", "한국어", "中文", "国语", "粤语", "ไทย", "العربية", "Русский"]
_SPK = "[\U0001F508\U0001F509\U0001F50A]"  # 🔈 🔉 🔊
_AUDIO_KW = r"\b(audio|languages?)\s*[:~\-–|]"


def _plain(h):
    return html.unescape(re.sub(r"<[^>]+>", "", h or ""))


def _is_lang_text(t):
    t = _plain(t)
    return bool(
        re.search(_SPK, t)
        or re.search(_AUDIO_KW, t, re.I)
        or any(n in t for n in _NATIVE)
        or detect_in_text(t)
    )


def strip_lang_lines(h):
    """Caption se purani language wali quote / line hata deta hai (baaki caption jaisa hai waisa)."""
    h = re.sub(
        r"<blockquote[^>]*>.*?</blockquote>",
        lambda m: "" if _is_lang_text(m.group(0)) else m.group(0),
        h or "",
        flags=re.S | re.I,
    )
    kept = []
    for ln in h.split("\n"):
        pl = _plain(ln).strip()
        if pl and (re.match(_SPK, pl) or re.match(_AUDIO_KW, pl, re.I)):
            continue
        kept.append(ln)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()


def clean_base(message, media):
    """Caption ka html (purani language hata ke). Khali ho toh file ka naam (bold)."""
    file_name = getattr(media, "file_name", "") or ""
    base = strip_lang_lines(message.caption.html) if message.caption else ""
    if not _plain(base).strip():
        base = f"<b>{html.escape(file_name)}</b>" if file_name else ""
    return base


def build_caption(base, file_name, langs, fallback_text):
    line = ""
    if langs:
        line = f"<blockquote>🔊 {_hashtags(langs)}</blockquote>"
    elif fallback_text:
        line = f"<blockquote>🔊 {fallback_text}</blockquote>"

    if len(_plain(base + line)) > 1000:  # Telegram caption limit 1024
        base = f"<b>{html.escape(file_name)}</b>" if file_name else ""
    return f"{base}\n\n{line}".strip() if base and line else (base or line)


async def _process(client, message):
    media = message.video or message.document or message.audio
    if not media:
        return

    file_name = getattr(media, "file_name", "") or ""
    base = clean_base(message, media)  # purani (galat ho sakti hai) language quote hata di

    langs, unresolved, n_audio = await scan_audio_languages(client, message, media)

    text = f"{file_name} {_plain(base)}"
    if not langs or unresolved or n_audio == 0:
        # file ke andar language tag nahi mila (und) -> file name / caption se poori karo
        for name in detect_in_text(text):
            if name not in langs:
                langs.append(name)

    logger.info("Lens: %s -> langs=%s (language-less tracks=%s, audio tracks=%s)", file_name, langs, unresolved, n_audio)

    fallback_text = ""
    if not langs:
        if detect_langs(text) == ["Dual Audio"]:
            fallback_text = "#DualAudio"
        elif SHOW_UNKNOWN:
            fallback_text = "#Unknown"

    caption = build_caption(base, file_name, langs, fallback_text)

    # Original file ka poster/cover (video_cover) copy mein bhi chahiye
    cover_media = getattr(media, "video_cover", None) or getattr(media, "cover", None)
    cover_id = getattr(cover_media, "file_id", None)

    new = None
    for _ in range(3):
        try:
            new = await message.copy(
                message.chat.id,
                caption=caption,
                parse_mode=enums.ParseMode.HTML,
                video_cover=cover_id,
            )
            break
        except FloodWait as e:
            await asyncio.sleep(e.value + 1)
        except Exception:
            if cover_id:  # cover ki wajah se error aaya toh bina cover ke bhej do
                logger.exception("Lens: cover ke saath send fail, bina cover ke bhej raha hu")
                cover_id = None
                continue
            logger.exception("Lens: file wapis bhejne mein error")
            return

    if new is None:
        return
    _own_ids.append((new.chat.id, new.id))

    if DELETE_ORIGINAL:
        try:
            await message.delete()
        except Exception as e:
            logger.warning("Lens: original delete nahi hua (bot ko Delete messages permission do): %s", e)


async def _worker(client, chat_id):
    """Chat ki files ko upload order (message id ascending) mein ek-ek karke process karta hai."""
    try:
        await asyncio.sleep(COLLECT_DELAY)  # thodi der ruko taaki saari files queue mein aa jaayein
        while True:
            heap = _queues[chat_id]
            if not heap:
                return
            _, _, message = heapq.heappop(heap)
            try:
                await _process(client, message)
            except Exception:
                logger.exception("Lens: process error")
    finally:
        _workers.pop(chat_id, None)


@Client.on_message(
    filters.chat(LENS_CHANNELS) & (filters.document | filters.video | filters.audio) & ~filters.me,
    group=-5,
)
async def lens_handler(client, message):
    if (message.chat.id, message.id) in _own_ids:
        return
    cid = message.chat.id
    logger.info("Lens: file mili chat=%s msg=%s -> queue mein", cid, message.id)
    heapq.heappush(_queues[cid], (message.id, next(_counter), message))
    if cid not in _workers:
        _workers[cid] = asyncio.create_task(_worker(client, cid))


_seen_other = set()


@Client.on_message(
    (filters.channel | filters.group) & (filters.document | filters.video | filters.audio) & ~filters.chat(LENS_CHANNELS),
    group=-6,
)
async def lens_debug(client, message):
    """Sirf diagnosis: batata hai ki kaunsi chat ki file aayi par LENS_CHANNELS mein match nahi hui."""
    cid = message.chat.id
    if cid in _seen_other or len(_seen_other) > 50:
        return
    _seen_other.add(cid)
    logger.info("Lens DEBUG: chat id=%s title=%s ki file aayi, par ye LENS_CHANNELS mein nahi hai (abhi: %s)",
                cid, message.chat.title, LENS_CHANNELS)


logger.info("Lens plugin loaded. Chats: %s | delete original: %s", LENS_CHANNELS, DELETE_ORIGINAL)
