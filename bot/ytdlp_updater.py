"""yt-dlp'ni avtomatik yangilash.

Instagram va YouTube saytlarini tez-tez o'zgartiradi; yt-dlp esa buni har bir-ikki haftada yangi
versiya bilan tuzatadi. Hostingdagi bot faqat deploy paytida o'rnatilgan versiyada qolib ketsa,
videolar "yuklab bo'lmadi" bo'la boshlaydi. Shuning uchun:
- ishga tushishda (run_all.py, yt_dlp import qilinishidan OLDIN) eng yangi versiya o'rnatiladi;
- har kuni tekshiriladi: yangi versiya chiqsa, bot bo'sh paytda o'zini qayta ishga tushiradi.

Bu modul yuqorida yt_dlp'ni import QILMAYDI — aks holda yangilangan versiya yuklanmay qoladi.
Hostingda (Railway) yoqilgan; boshqa joyda YTDLP_AUTO_UPDATE=true bilan yoqiladi."""
import asyncio
import importlib.metadata
import logging
import os
import subprocess
import sys
from collections.abc import Callable

logger = logging.getLogger(__name__)

PACKAGE = "yt-dlp[default,curl-cffi]"
CHECK_INTERVAL = 24 * 3600
IDLE_WAIT_LIMIT = 30 * 60  # yangi versiyaga o'tish uchun yuklashlar tugashini ko'pi bilan shuncha kutamiz


def enabled() -> bool:
    value = os.getenv("YTDLP_AUTO_UPDATE", "").strip().lower()
    if value:
        return value in ("1", "true", "yes", "ha")
    return bool(os.getenv("RAILWAY_ENVIRONMENT_NAME") or os.getenv("RAILWAY_SERVICE_ID"))


def installed_version() -> str | None:
    try:
        return importlib.metadata.version("yt-dlp")
    except importlib.metadata.PackageNotFoundError:
        return None


def upgrade() -> tuple[str | None, str | None]:
    """pip bilan yangilaydi. (oldingi versiya, hozirgi versiya) qaytaradi; xato bo'lsa — logga yozadi."""
    before = installed_version()
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pip", "install", "--upgrade", "--no-cache-dir",
             "--disable-pip-version-check", "--quiet", PACKAGE],
            capture_output=True, text=True, timeout=300,
        )
        if result.returncode != 0:
            logger.warning("yt-dlp yangilanmadi: %s", (result.stderr or result.stdout)[-500:])
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("yt-dlp yangilanmadi: %s", exc)
    return before, installed_version()


def update_on_startup() -> None:
    if not enabled():
        return
    before, after = upgrade()
    if before != after:
        logger.info("yt-dlp yangilandi: %s → %s", before, after)
    else:
        logger.info("yt-dlp eng yangi versiyada: %s", after)


async def run_daily_update(is_idle: Callable[[], bool]) -> None:
    """Har kuni yangi versiyani tekshiradi. O'rnatilsa — yuklashlar tugashini kutib, jarayonni qayta ishga
    tushiradi (o'sha konteynerda, os.execv), chunki allaqachon import qilingan yt_dlp'ni almashtirib bo'lmaydi."""
    if not enabled():
        return
    import yt_dlp.version

    loaded = yt_dlp.version.__version__
    while True:
        await asyncio.sleep(CHECK_INTERVAL)
        _, current = await asyncio.to_thread(upgrade)
        if not current or current == loaded:
            continue
        logger.info("yt-dlp'ning yangi versiyasi o'rnatildi (%s → %s), bot bo'sh paytda qayta ishga tushadi", loaded, current)
        waited = 0
        while not is_idle() and waited < IDLE_WAIT_LIMIT:
            await asyncio.sleep(10)
            waited += 10
        logger.info("Bot yangi yt-dlp bilan qayta ishga tushirilmoqda...")
        os.execv(sys.executable, [sys.executable, *sys.argv])
