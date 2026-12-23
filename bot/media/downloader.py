"""yt-dlp orqali video va qo'shiqlarni yuklab olish.

yt-dlp sinxron ishlaydi, shuning uchun uni alohida oqimda (asyncio.to_thread)
chaqiramiz — aks holda yuklash vaqtida bot boshqa foydalanuvchilarga javob bera olmaydi."""
import asyncio
import json
import logging
import os
import re
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import yt_dlp
from yt_dlp.cookies import YoutubeDLCookieJar
from yt_dlp.utils import DownloadError, match_filter_func

from bot.media.ffmpeg import ffmpeg_dir, has_audio, merge_audio
from shared.config import settings

logger = logging.getLogger(__name__)

# Avval alohida video + alohida ovoz (Instagram/YouTube ovozni ko'pincha alohida oqimda beradi),
# bo'lmasa — ovozi ichida bo'lgan bitta fayl. Sifat chegarasi formatda EMAS, saralashda (format_sort):
# avvalgi "height<=720" vertikal videolarni (720x1280 — Reels/Shorts/TikTok) butunlay chiqarib
# tashlab, ovozsiz zaxira variantga tushib qolardi.
VIDEO_FORMAT = "bv+ba/b"
# "res" — videoning KICHIK tomoni, ya'ni vertikal 720x1280 ham "720p" hisoblanadi
VIDEO_SORT = ["res:720", "vcodec:h264", "acodec:aac", "ext:mp4:m4a"]
# Birinchi urinish 50 MB dan oshsa — pastroq sifat
SMALL_VIDEO_SORT = ["res:480", "vcodec:h264", "acodec:aac", "ext:mp4:m4a"]
AUDIO_FORMAT = "ba[ext=m4a]/ba[ext=mp3]/ba/b"
MAX_SONG_DURATION = 15 * 60


class MediaError(Exception):
    """Foydalanuvchiga ko'rsatiladigan tushunarli xato."""


@dataclass
class VideoResult:
    path: Path
    title: str | None
    duration: float | None
    width: int | None
    height: int | None
    webpage_url: str | None
    # Platforma o'zi ko'rsatgan qo'shiq (TikTok/Instagram/YouTube Music metama'lumoti)
    meta_track: str | None
    meta_artist: str | None


@dataclass
class AudioResult:
    path: Path
    title: str | None
    artist: str | None
    duration: float | None
    webpage_url: str | None


class _QuietLogger:
    def debug(self, msg): pass
    def info(self, msg): pass
    def warning(self, msg): logger.warning("yt-dlp: %s", msg)  # masalan: "cookies are no longer valid"
    def error(self, msg): logger.info("yt-dlp: %s", msg)


def _base_opts(outdir: Path) -> dict:
    opts = {
        "outtmpl": str(outdir / "%(id).60s.%(ext)s"),
        "noplaylist": True,
        "playlistend": 1,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "logger": _QuietLogger(),
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 3,
        "ffmpeg_location": ffmpeg_dir(),
        "restrictfilenames": True,
        "http_headers": {"Accept-Language": "en-US,en;q=0.9"},
    }
    proxy = getattr(settings, "PROXY_URL", "")
    if proxy:
        opts["proxy"] = proxy
    cookie_file = _cookie_file()
    if cookie_file:
        opts["cookiefile"] = cookie_file
    return opts


_env_cookie_path: str | None = None
_env_cookie_checked = False


def _json_cookies_to_lines(raw: str) -> list[str]:
    """Brauzer kengaytmasi JSON formatida eksport qilgan cookies'ni Netscape qatorlariga o'giradi."""
    try:
        data = json.loads(raw)
    except ValueError:
        logger.warning("Cookies JSON'ga o'xshaydi, lekin uni o'qib bo'lmadi — e'tiborsiz qoldirildi")
        return []
    if isinstance(data, dict):
        data = data.get("cookies") or [data]
    lines = []
    for c in data if isinstance(data, list) else []:
        if not isinstance(c, dict) or not c.get("name") or not c.get("domain"):
            continue
        domain = str(c["domain"])
        include_sub = not c.get("hostOnly", False) or domain.startswith(".")
        expires = c.get("expirationDate") or c.get("expires") or 0
        try:
            expires = int(float(expires))
        except (TypeError, ValueError):
            expires = 0
        prefix = "#HttpOnly_" if c.get("httpOnly") else ""
        lines.append("\t".join([
            prefix + domain, "TRUE" if include_sub else "FALSE", str(c.get("path") or "/"),
            "TRUE" if c.get("secure") else "FALSE", str(max(expires, 0)),
            str(c["name"]), str(c.get("value", "")),
        ]))
    return lines


def _netscape_lines(raw: str) -> list[str]:
    """Netscape matnidan faqat to'g'ri cookie qatorlarini oladi (buzuqlarini tashlab yuboradi)."""
    lines = []
    for line in raw.replace("\\n", "\n").splitlines():
        line = line.strip()
        if not line or (line.startswith("#") and not line.startswith("#HttpOnly_")):
            continue
        parts = line.split("\t") if "\t" in line else line.split(None, 6)
        if len(parts) == 6:
            parts.append("")  # qiymati bo'sh cookie
        if len(parts) != 7:
            continue
        lines.append("\t".join(p.strip() for p in parts))
    return lines


def parse_cookie_text(raw: str) -> list[str]:
    """Cookies matnini (Netscape yoki brauzer kengaytmasining JSON eksporti) Netscape qatorlariga o'giradi."""
    raw = raw.strip().lstrip("\ufeff").strip().strip('"').strip()
    return _json_cookies_to_lines(raw) if raw.startswith(("[", "{")) else _netscape_lines(raw)


def cookie_domains(lines: list[str]) -> list[str]:
    return sorted({line.split("\t")[0].replace("#HttpOnly_", "").lstrip(".") for line in lines})


def _cookie_sources() -> list[tuple[str, list[str]]]:
    """Barcha cookies manbalari: COOKIES_FILE, COOKIES_TEXT* o'zgaruvchilari, botga yuborilgan fayllar."""
    sources = []
    if settings.COOKIES_FILE and os.path.exists(settings.COOKIES_FILE):
        sources.append((settings.COOKIES_FILE, parse_cookie_text(Path(settings.COOKIES_FILE).read_text("utf-8", "ignore"))))
    for name, value in sorted(os.environ.items()):
        if name.startswith("COOKIES_TEXT") and value.strip():
            sources.append((name, parse_cookie_text(value)))
    cookies_dir = Path(settings.COOKIES_DIR)
    if cookies_dir.is_dir():
        for f in sorted(cookies_dir.glob("*.txt")):
            sources.append((f"bot: {f.name}", parse_cookie_text(f.read_text("utf-8", "ignore"))))
    return sources


def cookie_status() -> list[tuple[str, int, list[str]]]:
    return [(name, len(lines), cookie_domains(lines)) for name, lines in _cookie_sources()]


def save_uploaded_cookies(raw: str) -> tuple[int, list[str]]:
    """Admin botga yuborgan cookies faylini saqlaydi: (cookie soni, saytlar)."""
    lines = parse_cookie_text(raw)
    if not lines:
        return 0, []
    domains = cookie_domains(lines)
    main = next((d for d in domains if any(k in d for k in ("instagram", "youtube", "tiktok"))), domains[0])
    cookies_dir = Path(settings.COOKIES_DIR)
    cookies_dir.mkdir(parents=True, exist_ok=True)
    target = cookies_dir / f"{re.sub(r'[^a-z0-9.]+', '_', main.lower())}.txt"
    target.write_text("# Netscape HTTP Cookie File\n" + "\n".join(lines) + "\n", encoding="utf-8")
    reset_cookie_cache()
    return len(lines), domains


def clear_uploaded_cookies() -> int:
    cookies_dir = Path(settings.COOKIES_DIR)
    removed = 0
    if cookies_dir.is_dir():
        for f in cookies_dir.glob("*.txt"):
            f.unlink(missing_ok=True)
            removed += 1
    reset_cookie_cache()
    return removed


def reset_cookie_cache() -> None:
    global _env_cookie_path, _env_cookie_checked
    _env_cookie_path = None
    _env_cookie_checked = False


def _cookie_file() -> str | None:
    """Barcha manbalardagi cookies'ni bitta Netscape fayliga yig'adi va yo'lini qaytaradi.

    Har qanday formatdagi xato cookies botni to'xtatmasligi kerak: JSON o'giriladi, buzuq qatorlar
    tashlanadi, fayl baribir o'qilmasa — yuklash cookies'siz davom etadi."""
    global _env_cookie_path, _env_cookie_checked
    if _env_cookie_checked:
        return _env_cookie_path
    _env_cookie_checked = True

    lines = []
    for name, found in _cookie_sources():
        logger.info("%s: %d ta cookie (%s)", name, len(found), ", ".join(cookie_domains(found)[:6]) or "—")
        lines.extend(found)
    if not lines:
        return None

    path = Path(settings.DOWNLOAD_DIR) / "cookies_combined.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# Netscape HTTP Cookie File\n" + "\n".join(lines) + "\n", encoding="utf-8")
    try:
        YoutubeDLCookieJar(str(path)).load(ignore_discard=True, ignore_expires=True)
    except Exception as exc:
        logger.warning("Cookies faylini o'qib bo'lmadi, yuklash cookies'siz davom etadi: %s", exc)
        return None
    _env_cookie_path = str(path)
    return _env_cookie_path


def _extract(opts: dict, url: str, download: bool) -> dict | None:
    """yt-dlp'ni ishga tushiradi; cookies sababli xato bo'lsa — cookies'siz yana bir marta urinadi."""
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(url, download=download)
    except DownloadError as exc:
        if "cookiefile" not in opts or "cookie" not in str(exc).lower():
            raise
        logger.warning("Cookies bilan xato (%s) — cookies'siz qayta urinilmoqda", exc)
        opts = {k: v for k, v in opts.items() if k != "cookiefile"}
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(url, download=download)


def _first_entry(info: dict) -> dict:
    # Instagram karusel yoki pleylist bo'lsa — birinchi elementni olamiz
    entries = info.get("entries")
    if entries:
        for entry in entries:
            if entry:
                return entry
        raise MediaError("Havolada video topilmadi.")
    return info


def _downloaded_path(info: dict) -> Path | None:
    for item in info.get("requested_downloads") or []:
        path = item.get("filepath")
        if path and os.path.exists(path):
            return Path(path)
    path = info.get("filepath") or info.get("_filename")
    if path and os.path.exists(path):
        return Path(path)
    return None


def _friendly_error(exc: Exception) -> MediaError:
    # Asl xatoni logga yozamiz — hostingda (Railway → Logs) aniq sababni ko'rish uchun
    logger.warning("Yuklab bo'lmadi: %s", exc)
    text = str(exc).lower()
    if "not a bot" in text or "confirm you" in text:
        # YouTube server (hosting) IP manzillarini "bot" deb to'sadi — cookies kerak
        return MediaError(
            "YouTube vaqtincha yuklashga ruxsat bermayapti. Birozdan so'ng qayta urinib ko'ring "
            "yoki boshqa havola yuboring."
        )
    if "private" in text and "rate" not in text:
        return MediaError("Bu video yopiq (private) akkauntda — yuklab bo'lmadi.")
    if any(marker in text for marker in ("login", "log in", "sign in", "cookies", "rate-limit", "rate limit",
                                         "empty media response")):
        return MediaError(
            "Platforma hozir bu videoni serverga bermayapti (login talab qilyapti). "
            "Adminga xabar berildi — birozdan so'ng qayta urinib ko'ring."
        )
    if "unavailable" in text or "not available" in text or "removed" in text or "404" in text:
        return MediaError("Video topilmadi yoki o'chirilgan.")
    if "duration" in text or "does not pass filter" in text:
        minutes = settings.MAX_VIDEO_DURATION // 60
        return MediaError(f"Video juda uzun. {minutes} daqiqagacha bo'lgan videolarni yuklay olaman.")
    if "no video formats" in text or "no formats" in text:
        return MediaError("Havolada video topilmadi (ehtimol bu rasm yoki matnli post).")
    return MediaError("Videoni yuklab bo'lmadi. Havolani tekshirib, qaytadan urinib ko'ring.")


def _download_video_sync(url: str, outdir: Path, sort: list[str]) -> VideoResult:
    opts = _base_opts(outdir)
    opts.update({
        "format": VIDEO_FORMAT,
        "format_sort": sort,
        "merge_output_format": "mp4",
        "match_filter": match_filter_func(f"duration <=? {settings.MAX_VIDEO_DURATION}"),
    })
    info = None
    last_exc: Exception | None = None
    for name, attempt_opts in _attempts(url, opts):
        try:
            with yt_dlp.YoutubeDL(attempt_opts) as ydl:
                info = ydl.extract_info(url, download=True)
        except DownloadError as exc:
            last_exc = exc
            if _is_youtube(url):
                _note_youtube_block(exc)
            else:
                _note_platform_block(exc)
            logger.warning("Video yuklanmadi [%s] %s: %s", name, url, exc)
            if _is_final_error(exc):
                break  # video yopiq/o'chirilgan/juda uzun — boshqa urinish yordam bermaydi
            continue
        if name != "standart":
            logger.info("Video yuklandi [%s]: %s", name, url)
        break
    if info is None and last_exc is not None:
        raise _friendly_error(last_exc) from last_exc
    if not info:
        raise MediaError("Video juda uzun yoki yuklab bo'lmadi.")

    entry = _first_entry(info)
    path = _downloaded_path(entry)
    if path is None:
        raise MediaError("Video juda uzun yoki yuklab bo'lmadi.")
    audio_formats = sum(1 for f in entry.get("formats") or [] if f.get("acodec") not in (None, "none"))
    logger.info(
        "Yuklandi: %s | format=%s | %sx%s | video=%s | audio=%s | ovozli formatlar soni=%s | cookies=%s",
        entry.get("extractor_key"), entry.get("format_id"), entry.get("width"), entry.get("height"),
        entry.get("vcodec"), entry.get("acodec"), audio_formats, "bor" if _cookie_file() else "yo'q",
    )
    return VideoResult(
        path=path,
        title=entry.get("title") or entry.get("description"),
        duration=entry.get("duration"),
        width=entry.get("width"),
        height=entry.get("height"),
        webpage_url=entry.get("webpage_url") or url,
        meta_track=entry.get("track"),
        meta_artist=(entry.get("artist") or entry.get("creator")) if entry.get("track") else None,
    )


async def _ensure_audio(url: str, result: VideoResult, outdir: Path) -> VideoResult:
    """Videoda ovoz yo'lagi bo'lmasa — audioni alohida yuklab, videoga qo'shadi."""
    if await has_audio(result.path):
        return result
    logger.warning("Video ovozsiz yuklandi, audio alohida yuklanmoqda: %s", url)
    audio_dir = outdir / "audio"
    audio_dir.mkdir(exist_ok=True)
    try:
        audio = await asyncio.to_thread(_download_audio_sync, url, audio_dir)
    except (DownloadError, MediaError) as exc:
        logger.warning("Audioni alohida yuklab bo'lmadi: %s", exc)
        return result
    if not await has_audio(audio.path):
        logger.warning("Alohida yuklangan faylda ham ovoz yo'q: %s", url)
        return result
    merged = outdir / "merged.mp4"
    if await merge_audio(result.path, audio.path, merged):
        result.path.unlink(missing_ok=True)
        result.path = merged
    return result


async def download_video(url: str, outdir: Path) -> VideoResult:
    limit = settings.MAX_UPLOAD_MB * 1024 * 1024
    result = await asyncio.to_thread(_download_video_sync, url, outdir, VIDEO_SORT)
    if result.path.stat().st_size > limit:
        # Juda katta — pastroq sifatda qayta urinib ko'ramiz (katta fayl ham qo'shiqni aniqlash uchun qoladi)
        small_dir = outdir / "small"
        small_dir.mkdir(exist_ok=True)
        try:
            small = await asyncio.to_thread(_download_video_sync, url, small_dir, SMALL_VIDEO_SORT)
        except MediaError:
            small = None
        if small is not None and small.path.stat().st_size < result.path.stat().st_size:
            result.path.unlink(missing_ok=True)
            result = small
    return await _ensure_audio(url, result, outdir)


# Qo'shiq nomidan olib tashlanadigan "shovqin" so'zlar (YouTube sarlavhalarida ko'p uchraydi)
_NOISE = re.compile(
    r"(?<!\w)(?:lyrics?|lirik[ai]?|karaok[eiy]|караоке|текст(?:\s+песни)?|"
    r"qo['ʻ‘’`]?shiq\s+matni|matni|official(?:\s+music)?(?:\s+video|\s+audio|\s+clip)?|"
    r"music\s+video|video\s*clip|videoclip|video\s*klip|klip|clip|audio|mp3|hd|hq|4k|"
    r"live|jonli(?:\s+ijro)?|premyera|premiere)(?!\w)",
    re.IGNORECASE,
)
_YEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
_BRACKETS = re.compile(r"[(\[{【「]([^)\]}】」]*)[)\]}】」]")


def clean_song_query(title: str) -> str:
    """YouTube sarlavhasini qidiruv uchun toza "ijrochi - nom" ko'rinishiga keltiradi:
    "Sardor Mirzaliyev - Maxluqolar | Videoclip 2026" → "Sardor Mirzaliyev - Maxluqolar"."""
    text = title or ""
    # Qavs ichida shovqin so'z yoki yil bo'lsa — qavsni butunlay olib tashlaymiz, (feat. X) kabilar qoladi
    text = _BRACKETS.sub(lambda m: " " if _NOISE.search(m.group(1)) or _YEAR.search(m.group(1)) else m.group(0), text)
    text = re.split(r"[|│｜]", text)[0]  # "Nom | Kanal nomi"
    text = _NOISE.sub(" ", text)
    text = _YEAR.sub(" ", text)
    text = re.sub(r"[^\w\s'ʻ‘’`&.,()\-–—]", " ", text)  # emoji va belgilar
    text = re.sub(r"\(\s*\)", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" -–—,.")
    return text or (title or "").strip()


def split_artist_title(title: str) -> tuple[str | None, str]:
    """ "Ijrochi - Nom" ko'rinishidagi sarlavhani ajratadi. Ajratib bo'lmasa — (None, toza nom)."""
    clean = clean_song_query(title)
    parts = re.split(r"\s+[-–—]\s*|\s*[-–—]\s+", clean, maxsplit=1)
    if len(parts) == 2 and parts[0].strip() and parts[1].strip():
        return parts[0].strip(), parts[1].strip()
    return None, clean


@dataclass
class SongCandidate:
    """Qidiruv natijasidagi bitta qo'shiq."""
    url: str
    title: str
    artist: str | None
    duration: float | None
    source: str  # youtube | soundcloud


def _search_sync(prefix: str, query: str, limit: int) -> list[SongCandidate]:
    opts = _base_opts(Path(settings.DOWNLOAD_DIR))
    opts.update({"extract_flat": "in_playlist", "noplaylist": False, "playlistend": limit})
    target = f"{prefix}{limit}:{query}"
    try:
        info = _extract(opts, target, download=False)
    except DownloadError:
        # Qidiruv uchun login shart emas: eskirgan cookies YouTube qidiruvini buzishi mumkin
        if "cookiefile" not in opts:
            raise
        opts.pop("cookiefile")
        info = _extract(opts, target, download=False)
    source = "soundcloud" if prefix == "scsearch" else "youtube"
    result = []
    for entry in (info or {}).get("entries") or []:
        if not entry:
            continue
        duration = entry.get("duration") or 0
        if duration and not (20 <= duration <= MAX_SONG_DURATION):
            continue  # juda qisqa (reklama/shorts) yoki juda uzun (mix, podkast)
        url = entry.get("url") or entry.get("webpage_url")
        if not url and entry.get("id") and source == "youtube":
            url = f"https://www.youtube.com/watch?v={entry['id']}"
        if not url or not entry.get("title"):
            continue
        result.append(SongCandidate(
            url=url,
            title=entry["title"],
            artist=entry.get("uploader") or entry.get("channel"),
            duration=duration or None,
            source=source,
        ))
    return result


def _deezer_search_sync(query: str, limit: int) -> list[SongCandidate]:
    """Deezer katalogi (kalit talab qilinmaydi, serverlarni to'smaydi) — faqat qo'shiq nomi va ijrochisi.
    Audio keyin "ijrochi - nom" bo'yicha YouTube/SoundCloud'dan yuklanadi."""
    url = "https://api.deezer.com/search?" + urllib.parse.urlencode({"q": query, "limit": limit})
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=15) as response:
        data = json.load(response)
    result = []
    for item in data.get("data") or []:
        title = item.get("title")
        if not title:
            continue
        result.append(SongCandidate(
            url=item.get("link") or f"deezer:{item.get('id')}",
            title=title,
            artist=(item.get("artist") or {}).get("name"),
            duration=item.get("duration") or None,
            source="deezer",
        ))
    return result


async def search_songs(query: str, limit: int = 6, downloadable_only: bool = False) -> list[SongCandidate]:
    """Qo'shiq nomi yoki matni (lyrics) bo'yicha qidiradi: YouTube → SoundCloud → Deezer katalogi.
    downloadable_only=True bo'lsa, faqat to'g'ridan-to'g'ri yuklab bo'ladigan manbalar (Deezer'siz)."""
    sources = [
        ("ytsearch", f"{query} lyrics"),
        ("ytsearch", query),
        ("scsearch", query),
    ]
    if not downloadable_only:
        sources.append(("deezer", query))
    for prefix, q in sources:
        try:
            if prefix == "deezer":
                found = await asyncio.to_thread(_deezer_search_sync, q, limit)
            else:
                found = await asyncio.to_thread(_search_sync, prefix, q, limit)
        except Exception as exc:  # qidiruv sahifasi to'silgan bo'lishi mumkin — keyingi manbaga o'tamiz
            logger.warning("Qidiruv xatosi (%s «%s»): %s", prefix, q, exc)
            continue
        logger.info("Qidiruv: %s «%s» → %d ta natija", prefix, q, len(found))
        if found:
            return found[:limit]
    return []


def _is_youtube(url: str) -> bool:
    host = urllib.parse.urlparse(url).netloc.lower()
    return host.endswith("youtube.com") or host.endswith("youtu.be")


def _alt_youtube_clients() -> list[str]:
    """Standart klient to'silganda sinab ko'riladigan YouTube klientlari (faqat shu yt-dlp versiyasida borlari)."""
    wanted = ["android_vr", "tv_simply", "web_safari", "mweb", "ios", "tv"]
    try:
        from yt_dlp.extractor.youtube._base import INNERTUBE_CLIENTS
    except ImportError:
        try:
            from yt_dlp.extractor.youtube import INNERTUBE_CLIENTS
        except ImportError:
            return wanted
    return [c for c in wanted if c in INNERTUBE_CLIENTS]


# YouTube server IP manzilini "bot" deb to'sgan oxirgi vaqt (admin'ga ogohlantirish uchun)
_youtube_blocked_at = 0.0


def _note_youtube_block(exc: Exception) -> None:
    global _youtube_blocked_at
    text = str(exc).lower()
    if "not a bot" in text or "confirm you" in text or "sign in" in text:
        _youtube_blocked_at = time.monotonic()


def youtube_blocked_recently(seconds: float = 600) -> bool:
    return bool(_youtube_blocked_at) and time.monotonic() - _youtube_blocked_at < seconds


# Instagram/TikTok login so'ragan yoki limitga tushgan oxirgi vaqt (cookies eskirgan bo'lishi mumkin)
_platform_blocked_at = 0.0
_PLATFORM_BLOCK_MARKERS = ("login required", "rate-limit", "rate limit", "empty media response",
                           "log in", "not available", "unable to extract", "403")


def _note_platform_block(exc: Exception) -> None:
    global _platform_blocked_at
    text = str(exc).lower()
    if any(marker in text for marker in _PLATFORM_BLOCK_MARKERS):
        _platform_blocked_at = time.monotonic()


def platform_blocked_recently(seconds: float = 600) -> bool:
    return bool(_platform_blocked_at) and time.monotonic() - _platform_blocked_at < seconds


def _is_final_error(exc: Exception) -> bool:
    """Qayta urinish foyda bermaydigan xatolar: video o'chirilgan, yopiq akkaunt, juda uzun."""
    text = str(exc).lower()
    return any(marker in text for marker in (
        "does not pass filter", "video has been removed", "this video is private",
        "private video", "video unavailable. this video has been removed", "copyright",
    ))


def _attempts(url: str, opts: dict) -> list[tuple[str, dict]]:
    """Yuklash urinishlari: standart → cookies'siz (eskirgan cookies yuklashni buzishi mumkin) →
    YouTube'da boshqa klientlar (android_vr, tv...) — hosting IP'si to'silganda ular ko'pincha ishlaydi."""
    attempts = [("standart", opts)]
    no_cookies = {k: v for k, v in opts.items() if k != "cookiefile"}
    if "cookiefile" in opts:
        attempts.append(("cookies'siz", no_cookies))
    if _is_youtube(url):
        clients = _alt_youtube_clients()
        if clients:
            attempts.append((
                f"klientlar: {','.join(clients)}",
                {**no_cookies, "extractor_args": {"youtube": {"player_client": clients}}},
            ))
            if "cookiefile" in opts:
                # Ba'zi klientlar cookies bilan ishlaydi — to'liq to'silganda oxirgi imkoniyat
                attempts.append((
                    f"cookies + klientlar: {','.join(clients)}",
                    {**opts, "extractor_args": {"youtube": {"player_client": clients}}},
                ))
    proxy = settings.DOWNLOAD_PROXY
    if proxy and opts.get("proxy") != proxy:
        # Hamma to'g'ridan-to'g'ri urinishlar to'silsa — rezidensial proksi orqali (serverni to'smaydi)
        attempts.append(("proksi", {**opts, "proxy": proxy}))
        if "cookiefile" in opts:
            attempts.append(("proksi, cookies'siz", {**no_cookies, "proxy": proxy}))
        if _is_youtube(url):
            clients = _alt_youtube_clients()
            if clients:
                attempts.append((
                    "proksi + klientlar",
                    {**no_cookies, "proxy": proxy, "extractor_args": {"youtube": {"player_client": clients}}},
                ))
    return attempts


def _audio_attempts(url: str, outdir: Path) -> list[tuple[str, dict]]:
    opts = _base_opts(outdir)
    opts["format"] = AUDIO_FORMAT
    return _attempts(url, opts)


def _download_audio_sync(url: str, outdir: Path) -> AudioResult:
    last_exc: Exception | None = None
    for name, opts in _audio_attempts(url, outdir):
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
            entry = _first_entry(info or {})
            path = _downloaded_path(entry)
            if path is None:
                raise MediaError("Qo'shiqni yuklab bo'lmadi.")
        except (DownloadError, MediaError) as exc:
            last_exc = exc
            if _is_youtube(url):
                _note_youtube_block(exc)
            logger.warning("Audio yuklanmadi [%s] %s: %s", name, url, exc)
            continue
        if name != "standart":
            logger.info("Audio yuklandi [%s]: %s", name, url)
        return AudioResult(
            path=path,
            title=entry.get("track") or entry.get("title"),
            artist=entry.get("artist") or entry.get("uploader"),
            duration=entry.get("duration"),
            webpage_url=entry.get("webpage_url") or url,
        )
    raise last_exc or MediaError("Qo'shiqni yuklab bo'lmadi.")


async def download_song(url: str, fallback_query: str, outdir: Path,
                        expected_duration: float | None = None) -> AudioResult | None:
    """Audioni yuklaydi. YouTube hostingni to'sib qo'ysa — xuddi shu qo'shiqni SoundCloud'dan qidiradi.

    fallback_query — toza "ijrochi - nom" (kanal nomi va "lyrics" kabi so'zlarsiz), aks holda
    SoundCloud hech narsa topmaydi."""
    try:
        return await asyncio.to_thread(_download_audio_sync, url, outdir)
    except Exception as exc:
        logger.warning("Audio yuklanmadi (%s): %s", url, exc)

    queries = list(dict.fromkeys(q for q in (clean_song_query(fallback_query), fallback_query) if q))
    tried = {url}
    for query in queries:
        try:
            found = await asyncio.to_thread(_search_sync, "scsearch", query, 8)
        except Exception as exc:
            logger.warning("SoundCloud qidiruvi ishlamadi (%s): %s", query, exc)
            continue
        logger.info("SoundCloud zaxira qidiruvi «%s» → %d ta natija", query, len(found))
        if expected_duration:
            # Davomiyligi mos keladigan treklar oldinga (tartib shu guruhlar ichida saqlanadi)
            found.sort(key=lambda c: not (c.duration and abs(c.duration - expected_duration) <= 25))
        for candidate in found:
            if candidate.url in tried:
                continue
            tried.add(candidate.url)
            # Ba'zi SoundCloud treklari DRM bilan himoyalangan — ularni o'tkazib, keyingisini sinaymiz
            try:
                return await asyncio.to_thread(_download_audio_sync, candidate.url, outdir)
            except Exception as exc:
                logger.info("SoundCloud trek yuklanmadi (%s): %s", candidate.url, exc)
    logger.warning("SoundCloud'dan ham yuklab bo'lmadi: %s", fallback_query)
    return None


async def find_and_download_song(query: str, outdir: Path) -> AudioResult | None:
    """Aniqlangan qo'shiqning to'liq versiyasini qidirib, audiosini yuklaydi."""
    candidates = await search_songs(query, limit=5, downloadable_only=True)
    if not candidates:
        return None
    return await download_song(candidates[0].url, query, outdir)
