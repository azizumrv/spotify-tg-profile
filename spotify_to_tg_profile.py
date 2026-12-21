"""
Spotify -> музыка в профиле Telegram (последние 5 треков).

Как работает:
  1. Раз в POLL_SECONDS смотрим, что играет в Spotify. Если трек играет >= MIN_LISTEN_SECONDS и его ещё нет в профиле:
       - ищем трек на YouTube Music через yt-dlp и качаем аудио (совпадение проверяем по длительности из Spotify),
       - заливаем файл в "Избранное" (Saved Messages) аккаунта Telegram,
       - добавляем документ в музыку профиля (account.saveMusic).
  3. Если треков стало больше 5, убираем из профиля самый старый (только после успешного добавления нового).

Нужно:
  pip install spotipy telethon yt-dlp python-dotenv
  ffmpeg в PATH
  в файле .env рядом со скриптом:
    SPOTIPY_CLIENT_ID, SPOTIPY_CLIENT_SECRET, SPOTIPY_REDIRECT_URI (например http://127.0.0.1:8888/callback)
    TG_API_ID, TG_API_HASH   (https://my.telegram.org -> API development tools)
    Необязательные (в скобках значение по умолчанию):
      DEBUG=1                  подробные логи в консоли (выкл.)
      POLL_SECONDS=15          как часто проверять Spotify, сек (мин. 5)
      MIN_LISTEN_SECONDS=20    сколько секунд трек должен играть, чтобы попасть в профиль
      MAX_TRACKS=5             сколько треков держать в профиле (1..20)
      RETRY_AFTER_FAIL=600     пауза перед повторной попыткой скачать трек, сек
      DURATION_TOLERANCE=5     допуск по длительности при поиске на YouTube, сек
      AUDIO_FORMAT=m4a         m4a (быстро) или mp3 (совместимее)

Логи:
  - консоль: INFO (или DEBUG, если DEBUG=1)
  - файл app.log: всегда DEBUG, с ротацией (3 x 2 МБ). Присылай его при ошибках.
  - ключи и токены в логи не пишутся.

Важно:
  - Нужна версия Telethon, где есть account.saveMusic (свежий layer). Если импорт падает: pip install -U telethon.
  - Музыка в профиле видна другим людям. Заливать чужие треки, скачанные с YouTube, = риск по авторским правам.
    Используй на свой риск / для своих или лицензированных файлов.
"""
import asyncio
import json
import logging
import os
import platform
import shutil
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import quote

# ---------- .env ----------
try:
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).with_name(".env"))
except ImportError:
    pass

# ---------- логирование ----------
DEBUG = os.environ.get("DEBUG", "").lower() in ("1", "true", "yes")
LOG_FILE = Path(__file__).with_name("app.log")

log = logging.getLogger("sync")


# ---------- цвета в консоли ----------
RESET = "\033[0m"
BOLD = "\033[1m"
C = {
    "gray": "\033[90m", "red": "\033[91m", "green": "\033[92m", "yellow": "\033[93m",
    "blue": "\033[94m", "magenta": "\033[95m", "cyan": "\033[96m",
}
# (начало сообщения, цвет). Первое совпадение выигрывает.
COLOR_RULES = [
    ("Добавлен в профиль", BOLD + C["green"]),
    ("Убран из профиля", BOLD + C["magenta"]),
    ("Профиль сейчас", BOLD + C["yellow"]),
    ("Найдено совпадение", C["cyan"]),
    ("Скачано за", C["green"]),
    ("Залито в Избранное", C["green"]),
    ("Скачиваю", C["blue"]),
    ("Повторное прослушивание", C["blue"]),
    ("Список изменился", C["blue"]),
    ("Старт", BOLD + C["cyan"]),
    ("Spotify: вошли", C["green"]),
    ("Telegram: вошли", C["green"]),
]


def enable_windows_ansi() -> None:
    if os.name == "nt":
        try:
            import ctypes

            k = ctypes.windll.kernel32
            k.SetConsoleMode(k.GetStdHandle(-11), 7)  # включить обработку ANSI-цветов
        except Exception:
            pass


class ColorFormatter(logging.Formatter):
    def __init__(self, fmt, datefmt, use_color: bool):
        super().__init__(fmt, datefmt)
        self.use_color = use_color

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        if not self.use_color:
            return text
        msg = record.getMessage()
        if record.levelno >= logging.ERROR:
            color = BOLD + C["red"]
        elif record.levelno == logging.WARNING:
            color = C["yellow"]
        elif record.levelno == logging.DEBUG:
            color = C["gray"]
        else:
            color = next((c for prefix, c in COLOR_RULES if msg.startswith(prefix)), "")
        return f"{color}{text}{RESET}" if color else text


def setup_logging() -> None:
    enable_windows_ansi()
    use_color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
    fmt = ColorFormatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S", use_color)
    file_fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")

    console = logging.StreamHandler(sys.stdout)
    console.setLevel(logging.DEBUG if DEBUG else logging.INFO)
    console.setFormatter(fmt)

    file_h = RotatingFileHandler(LOG_FILE, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    file_h.setLevel(logging.DEBUG)
    file_h.setFormatter(file_fmt)

    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    root.addHandler(console)
    root.addHandler(file_h)

    # Сторонние библиотеки: в консоль только предупреждения, в файл - подробнее при DEBUG=1
    for name in ("telethon", "spotipy", "urllib3"):
        logging.getLogger(name).setLevel(logging.DEBUG if DEBUG else logging.WARNING)


setup_logging()

required = ["SPOTIPY_CLIENT_ID", "SPOTIPY_CLIENT_SECRET", "SPOTIPY_REDIRECT_URI", "TG_API_ID", "TG_API_HASH"]
missing = [k for k in required if not os.environ.get(k)]
if missing:
    log.error("Не заданы переменные: %s. Проверь файл .env рядом со скриптом.", ", ".join(missing))
    sys.exit(1)

import spotipy  # noqa: E402
from spotipy.oauth2 import SpotifyOAuth  # noqa: E402
import yt_dlp  # noqa: E402
from telethon import TelegramClient  # noqa: E402
from telethon.tl.types import DocumentAttributeAudio  # noqa: E402

try:
    from telethon.tl.functions.account import SaveMusicRequest
except ImportError:
    log.error("В этой версии Telethon нет account.saveMusic. Обнови: pip install -U telethon")
    sys.exit(1)

# ---------- настройки (можно менять в .env) ----------
def env_int(name: str, default: int, minimum: int = 0, maximum: int | None = None) -> int:
    """Читает целое число из .env; при ошибке или выходе за границы берёт безопасное значение."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        log.warning("%s=%r не число, использую %s", name, raw, default)
        return default
    if value < minimum or (maximum is not None and value > maximum):
        clamped = max(minimum, value if maximum is None else min(value, maximum))
        log.warning("%s=%s вне допустимых границ (%s..%s), использую %s", name, value, minimum, maximum, clamped)
        return clamped
    return value


# Сколько треков держать в профиле
MAX_TRACKS = env_int("MAX_TRACKS", 5, minimum=1, maximum=20)
# Как часто проверять, что играет в Spotify (сек). Меньше 5 нельзя: упрёмся в лимиты Spotify API.
POLL_SECONDS = env_int("POLL_SECONDS", 15, minimum=5)
# Трек попадает в профиль, только когда он играет не меньше стольких секунд (чтобы не добавлять пролистанные).
MIN_LISTEN_SECONDS = env_int("MIN_LISTEN_SECONDS", 20, minimum=0)
# Если трек не удалось скачать, не пытаться снова столько секунд (чтобы не долбить YouTube).
RETRY_AFTER_FAIL = env_int("RETRY_AFTER_FAIL", 600, minimum=0)
# Насколько длительность найденного видео может отличаться от Spotify (сек).
# Отсеивает лайвы, ремиксы, клипы с интро.
DURATION_TOLERANCE = env_int("DURATION_TOLERANCE", 5, minimum=0)

# "m4a" = быстро (без пережатия, ffmpeg только упаковывает аудио-дорожку YouTube).
# "mp3" = медленнее (перекодирование), но самый совместимый формат.
AUDIO_FORMAT = os.environ.get("AUDIO_FORMAT", "m4a").strip().lower()
if AUDIO_FORMAT not in ("m4a", "mp3"):
    log.warning("AUDIO_FORMAT=%r не поддерживается (m4a или mp3), использую m4a", AUDIO_FORMAT)
    AUDIO_FORMAT = "m4a"

WORK_DIR = Path("downloads")
STATE_FILE = Path("state.json")  # {"uploaded": {track_id: {msg_id, name}}, "history": [track_ids, новые первыми]}

SCOPE = "user-read-recently-played user-read-currently-playing"


def tname(track: dict) -> str:
    return f"{track['artist']} - {track['title']}"


class YDLLogger:
    """Перенаправляет вывод yt-dlp в наш лог."""

    def debug(self, msg):
        log.debug("[yt-dlp] %s", msg)

    def info(self, msg):
        log.debug("[yt-dlp] %s", msg)

    def warning(self, msg):
        log.warning("[yt-dlp] %s", msg)

    def error(self, msg):
        log.error("[yt-dlp] %s", msg)


# ---------- состояние ----------
def load_state() -> dict:
    state = {"uploaded": {}, "history": []}
    if STATE_FILE.exists():
        try:
            state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            log.exception("state.json повреждён, начинаю с чистого состояния")
            state = {"uploaded": {}, "history": []}
    state.setdefault("uploaded", {})
    if "history" not in state:  # старый формат: был список "profile"
        state["history"] = list(state.get("profile", []))
        log.info("Состояние мигрировано из старого формата (%d треков)", len(state["history"]))
    state.pop("profile", None)
    log.debug("Состояние загружено: загружено %d, в истории %d", len(state["uploaded"]), len(state["history"]))
    return state


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    log.debug("Состояние сохранено")


# ---------- Spotify ----------
def get_top_tracks(sp: spotipy.Spotify) -> list[dict]:
    """Текущий трек (если играет) + недавно сыгранные, без повторов, новые первыми."""
    items = []

    t0 = time.time()
    current = sp.current_user_playing_track()
    if current and current.get("is_playing") and current.get("item"):
        items.append(current["item"])
        log.debug("Сейчас играет: %s", current["item"].get("name"))
    else:
        log.debug("Сейчас ничего не играет")

    recent = sp.current_user_recently_played(limit=30)
    for entry in recent["items"]:
        items.append(entry["track"])
    log.debug("Spotify ответил за %.2f c, записей истории: %d", time.time() - t0, len(recent["items"]))

    seen, result = set(), []
    for t in items:
        if not t or not t.get("id") or t["id"] in seen:
            continue
        seen.add(t["id"])
        result.append(
            {
                "id": t["id"],
                "title": t["name"],
                "artist": ", ".join(a["name"] for a in t["artists"]),
                "duration": int(t["duration_ms"] / 1000),
                "url": t["external_urls"]["spotify"],
            }
        )
        if len(result) == MAX_TRACKS:
            break
    return result


# ---------- поиск и скачивание через yt-dlp ----------
def find_match(track: dict) -> str | None:
    """Ищем на YouTube Music, затем на YouTube; берём кандидата с ближайшей длительностью."""
    query = f"{track['artist']} {track['title']}"
    sources = [
        ("YouTube Music", "https://music.youtube.com/search?q=" + quote(query)),
        ("YouTube", f"ytsearch8:{query} audio"),
    ]
    opts = {"quiet": True, "no_warnings": True, "extract_flat": True, "skip_download": True, "logger": YDLLogger()}

    for label, src in sources:
        t0 = time.time()
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(src, download=False)
        except Exception as e:
            log.warning("Поиск (%s) не удался: %s", label, e)
            log.debug("Трейс поиска", exc_info=True)
            continue

        entries = [e for e in (info.get("entries") or []) if e]
        log.debug("Поиск (%s) за %.1f c: %d результатов по запросу %r", label, time.time() - t0, len(entries), query)

        candidates = []
        for e in entries:
            dur = e.get("duration")
            if not dur or not e.get("id"):
                log.debug("  пропуск (нет длительности/id): %s", e.get("title"))
                continue
            diff = abs(dur - track["duration"])
            ok = diff <= DURATION_TOLERANCE
            log.debug("  %s [%s] %ss (разница %ss) -> %s", e.get("title"), e["id"], dur, diff, "подходит" if ok else "не подходит")
            if ok:
                candidates.append((diff, e["id"]))

        if candidates:
            candidates.sort()
            log.info("Найдено совпадение (%s): %s", label, candidates[0][1])
            return f"https://www.youtube.com/watch?v={candidates[0][1]}"
        log.info("В %s подходящего по длительности нет (Spotify: %ss, допуск ±%ss)", label, track["duration"], DURATION_TOLERANCE)
    return None


def download_track(track: dict) -> Path | None:
    url = find_match(track)
    if not url:
        log.warning("Не нашли совпадение для: %s", tname(track))
        return None

    out = WORK_DIR / track["id"]
    out.mkdir(parents=True, exist_ok=True)
    if AUDIO_FORMAT == "m4a":
        fmt = "bestaudio[ext=m4a]/bestaudio"
        pp = [{"key": "FFmpegExtractAudio", "preferredcodec": "m4a"}]  # AAC уже есть -> просто remux
    else:
        fmt = "bestaudio/best"
        pp = [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}]
    pp.append({"key": "FFmpegMetadata", "add_metadata": True})

    opts = {
        "quiet": True,
        "no_warnings": True,
        "logger": YDLLogger(),
        "format": fmt,
        "outtmpl": str(out / "%(id)s.%(ext)s"),
        "postprocessors": pp,
        "concurrent_fragment_downloads": 4,
        "socket_timeout": 30,
        "retries": 3,
    }
    log.info("Скачиваю: %s <- %s (формат %s)", tname(track), url, AUDIO_FORMAT)
    t0 = time.time()
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])
    except Exception as e:
        log.error("Скачивание не удалось: %s", e)
        log.debug("Трейс скачивания", exc_info=True)
        shutil.rmtree(out, ignore_errors=True)
        return None

    files = list(out.glob(f"*.{AUDIO_FORMAT}"))
    if not files:
        log.error("Файл *.%s не появился в %s (есть: %s)", AUDIO_FORMAT, out, [f.name for f in out.iterdir()])
        return None
    size_mb = files[0].stat().st_size / 1_048_576
    log.info("Скачано за %.1f c, %.1f МБ", time.time() - t0, size_mb)
    return files[0]


# ---------- Telegram ----------
async def upload_to_saved(client: TelegramClient, track: dict, path: Path) -> int:
    t0 = time.time()
    msg = await client.send_file(
        "me",
        str(path),
        attributes=[
            DocumentAttributeAudio(
                duration=track["duration"],
                title=track["title"],
                performer=track["artist"],
            )
        ],
        force_document=False,
    )
    log.info("Залито в Избранное за %.1f c (message id %s)", time.time() - t0, msg.id)
    return msg.id


async def get_document(client: TelegramClient, msg_id: int):
    msg = await client.get_messages("me", ids=msg_id)
    if not msg or not msg.document:
        log.warning("Сообщение %s в Избранном не найдено или без документа (удалено?)", msg_id)
        return None
    return msg.document


def doc_name(doc, fallback: str) -> str:
    for attr in getattr(doc, "attributes", []):
        if isinstance(attr, DocumentAttributeAudio) and (attr.performer or attr.title):
            return f"{attr.performer or '?'} - {attr.title or '?'}"
    return fallback


async def profile_save(client: TelegramClient, doc) -> None:
    # Без after_id трек, насколько я знаю, ставится первым в списке. Проверь на практике.
    await client(SaveMusicRequest(id=doc))


async def profile_unsave(client: TelegramClient, doc) -> None:
    await client(SaveMusicRequest(id=doc, unsave=True))


# ---------- основной цикл ----------
def item_to_track(t: dict) -> dict:
    return {
        "id": t["id"],
        "title": t["name"],
        "artist": ", ".join(a["name"] for a in t["artists"]),
        "duration": int(t["duration_ms"] / 1000),
        "url": t["external_urls"]["spotify"],
    }


def get_current_track(sp) -> tuple[dict, int] | None:
    """Что играет прямо сейчас: (трек, сколько секунд уже играет)."""
    cur = sp.current_user_playing_track()
    if not cur or not cur.get("is_playing"):
        log.debug("Сейчас ничего не играет")
        return None
    item = cur.get("item")
    if not item or item.get("type") != "track" or item.get("is_local") or not item.get("id"):
        log.debug("Играет не трек из каталога (реклама/подкаст/локальный файл), пропускаю")
        return None
    return item_to_track(item), int((cur.get("progress_ms") or 0) / 1000)


async def evict(client, state, tid: str) -> None:
    """Убрать самый старый трек из профиля."""
    entry = state["uploaded"].get(tid)
    if not entry:
        log.warning("Нечего убирать: %s нет в uploaded", tid)
        return
    doc = await get_document(client, entry["msg_id"])
    if doc:
        await profile_unsave(client, doc)
        log.info("Убран из профиля (самый старый): %s", entry.get("name") or doc_name(doc, tid))


async def add_to_profile(client, state, failed: dict, track: dict) -> None:
    tid = track["id"]
    history = state["history"]

    if tid in history:  # уже в профиле: только поднимаем в истории, из Telegram ничего не удаляем
        if history[0] != tid:
            history.remove(tid)
            history.insert(0, tid)
            save_state(state)
            log.info("Повторное прослушивание, поднят в истории: %s", tname(track))
        return

    wait = failed.get(tid, 0) + RETRY_AFTER_FAIL - time.time()
    if wait > 0:
        log.debug("Пропускаю %s: недавно не удалось скачать, повтор через %.0f c", tname(track), wait)
        return

    # 1) сначала убеждаемся, что трек удалось скачать и залить. Только потом что-то удаляем.
    if tid not in state["uploaded"]:
        path = download_track(track)
        if not path:
            failed[tid] = time.time()
            return
        msg_id = await upload_to_saved(client, track, path)
        state["uploaded"][tid] = {"msg_id": msg_id, "name": tname(track)}
        shutil.rmtree(WORK_DIR / tid, ignore_errors=True)
        save_state(state)
    else:
        log.debug("%s уже залит ранее, повторно не скачиваю", tname(track))
    failed.pop(tid, None)

    doc = await get_document(client, state["uploaded"][tid]["msg_id"])
    if not doc:
        state["uploaded"].pop(tid, None)  # сообщение удалили: в следующий раз зальём заново
        save_state(state)
        return

    # 2) добавляем в профиль и в начало истории
    await profile_save(client, doc)
    history.insert(0, tid)
    log.info("Добавлен в профиль: %s", tname(track))

    # 3) убираем только лишнее с самого конца (самые старые)
    while len(history) > MAX_TRACKS:
        await evict(client, state, history.pop())

    save_state(state)
    lines = "\n".join(f"  {i}. {state['uploaded'].get(t, {}).get('name', t)}" for i, t in enumerate(history, 1))
    log.info("Профиль сейчас (%d):\n%s", len(history), lines)


async def sync_once(sp, client, state, failed: dict) -> None:
    # Первый запуск: заполняем из недавно сыгранных Spotify (от старых к новым)
    if not state["history"]:
        log.info("История пуста, заполняю из недавно сыгранных треков Spotify")
        for t in reversed(get_top_tracks(sp)):
            await add_to_profile(client, state, failed, t)

    cur = get_current_track(sp)
    if not cur:
        return
    track, progress = cur
    log.debug("Играет: %s (%s c)", tname(track), progress)

    if state["history"] and state["history"][0] == track["id"]:
        return  # это и так самый свежий трек
    if progress < MIN_LISTEN_SECONDS:
        log.debug("Играет только %s c (< %s), жду", progress, MIN_LISTEN_SECONDS)
        return

    await add_to_profile(client, state, failed, track)


async def main() -> None:
    log.info("Старт. Python %s, %s, yt-dlp %s", platform.python_version(), platform.system(), yt_dlp.version.__version__)
    log.info(
        "Настройки: треков=%s, опрос=%sс, мин. прослушивание=%sс, формат=%s, допуск длительности=±%sс, пауза после ошибки=%sс, DEBUG=%s",
        MAX_TRACKS, POLL_SECONDS, MIN_LISTEN_SECONDS, AUDIO_FORMAT, DURATION_TOLERANCE, RETRY_AFTER_FAIL, DEBUG,
    )
    log.info("ffmpeg: %s", shutil.which("ffmpeg") or "НЕ НАЙДЕН (установи и перезапусти терминал)")
    log.info("Подробный лог пишется в %s", LOG_FILE)

    sp = spotipy.Spotify(auth_manager=SpotifyOAuth(scope=SCOPE, open_browser=True))
    me = sp.current_user()
    log.info("Spotify: вошли как %s", me.get("display_name") or me.get("id"))

    client = TelegramClient("session", int(os.environ["TG_API_ID"]), os.environ["TG_API_HASH"])
    await client.start()  # при первом запуске спросит телефон и код
    tg_me = await client.get_me()
    log.info("Telegram: вошли как %s", tg_me.first_name)

    state = load_state()
    failed: dict[str, float] = {}
    cycle = 0

    while True:
        cycle += 1
        t0 = time.time()
        try:
            await sync_once(sp, client, state, failed)
        except Exception as e:  # не падаем из-за временных ошибок
            log.exception("Ошибка в цикле №%d: %s: %s", cycle, type(e).__name__, e)
        log.debug("Цикл №%d занял %.1f c, следующий через %ss", cycle, time.time() - t0, POLL_SECONDS)
        await asyncio.sleep(POLL_SECONDS)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Остановлено пользователем")
