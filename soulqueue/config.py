"""Переменные окружения и постоянные значения."""
import os

DB_PATH = os.environ.get("DB_PATH", "/data/tracks.db")
# Сервис рассчитан на скорость: медленный пир сразу меняется на другого.
DEFAULT_STALL_SECONDS = 5
DEFAULTS = {
    "slskd_url": os.environ.get("SLSKD_URL", "http://slskd:5030").rstrip("/"),
    "api_key": os.environ.get("SLSKD_API_KEY", ""),
    "search_seconds": int(os.environ.get("SEARCH_SECONDS", "30")),
    "retry_seconds": int(os.environ.get("RETRY_SECONDS", "90")),
    "concurrency": int(os.environ.get("CONCURRENCY", "3")),
    "match_threshold": int(os.environ.get("MATCH_THRESHOLD", "25")),
    "retry_match_threshold": int(os.environ.get("RETRY_MATCH_THRESHOLD", "15")),
    "download_stall_seconds": int(os.environ.get("DOWNLOAD_STALL_SECONDS", str(DEFAULT_STALL_SECONDS))),
    "download_max_retries": int(os.environ.get("DOWNLOAD_MAX_RETRIES", "5")),
    "retry_enabled": os.environ.get("RETRY_ENABLED", "true").lower() == "true",
    "burst_searches": os.environ.get("BURST_SEARCHES", "false").lower() == "true",
    # Забирать результаты поиска раньше и начинать «Мою волну» с быстрых файлов.
    "fast_search": os.environ.get("FAST_SEARCH", "true").lower() == "true",
    # Брать MP3 320, а FLAC — только если он скачается намного быстрее.
    "prefer_mp3": os.environ.get("PREFER_MP3", "true").lower() == "true",
    "lastfm_api_key": os.environ.get("LASTFM_API_KEY", ""),
    "lastfm_shared_secret": os.environ.get("LASTFM_SHARED_SECRET", ""),
    "lastfm_username": os.environ.get("LASTFM_USERNAME", ""),
    "lastfm_session_key": "",
    "lastfm_auth_token": "",
    # Подключение из интерфейса; пока оно пустое, действуют переменные NAVIDROME_*.
    "navidrome_url": "", "navidrome_username": "", "navidrome_password": "", "navidrome_enabled": "true",
    # Хеш ключа, с которым плеер обращается к /api/v1; сам ключ не хранится.
    "api_access_key_hash": "",
    # Сколько процентов отправных точек «Волны» брать из прослушиваний.
    "wave_history_share": "60",
    # Запас «Моей волны», наибольший процент уже прослушанных треков и песен самого исполнителя в волне по нему.
    "wave_stock": "10", "wave_familiar": "33", "wave_own_share": "25",
    # Свои доли источников у отдельных видов волн: {"artist": {"yandex": 100}}.
    "wave_kind_shares": "{}",
    # Доли треков для «Всех источников», в процентах.
    "wave_source_shares": '{"yandex": 25, "deezer": 25, "listenbrainz": 25, "youtube": 25}',
    # Всё, что попало в очередь и плейлисты до этого времени, «Волна» может предлагать снова.
    "wave_forgotten_at": "0",
    # Автопополнение «Моей волны»: включено ли, время последнего прослушивания и число заказов после него.
    "wave_autofill": "true", "wave_last_heard": "0", "wave_autofill_tries": "0",
    # Когда автопополнение заказывало в последний раз: паузы между заказами не сбрасываются перезапуском.
    "wave_autofill_at": "0", "wave_autofill_portion": "",
    # Лог «Волны» один; эти номера строк отмечают, откуда начинаются подробный лог и постоянный.
    "wave_log_from": "0", "wave_history_log_from": "0",
    # Какой подбор сейчас в «Моей волне» и с какого времени: более ранние треки в плейлист уже не попадают.
    # Заново она начинается, только когда об этом просит плеер.
    "wave_run": "", "wave_from": "0",
    # Известность треков для каждого вида волны (JSON); не заданные — «Известное».
    "wave_levels": "{}",
    # Сколько волн по треку и исполнителю хранится у каждого.
    "wave_slots": "5",
    # Отправные точки «Волны», по одному исполнителю на строку; список меняется в интерфейсе.
    "wave_artists": "\n".join((
        "Ария", "Пилот", "Екатерина Яшникова", "Мастер", "Чёрный Обелиск", "Чайф", "Наутилус Помпилиус", "Мельница",
        "Король и Шут", "Йорш", "ZZ Top", "Within Temptation", "Teräsbetoni", "Scorpions", "Twisted Sister", "Queen",
        "Nightwish", "Manntra", "Manowar")),
}
MAX_STALL_SECONDS = 86400
# За частые поиски сервер Soulseek временно блокирует, поэтому их число за промежуток ограничено; 0 — без ограничения.
SEARCH_LIMIT = int(os.environ.get("SEARCH_LIMIT", "34"))
SEARCH_LIMIT_SECONDS = int(os.environ.get("SEARCH_LIMIT_SECONDS", "220"))
WAVE_PLAYLIST_ID = "my_wave"
WAVE_NAME = "Моя волна"
# Волны по запросу. У волн по треку и исполнителю несколько сменяемых мест, остальным достаётся по постоянному плейлисту.
# Номера всех начинаются с wave_. Файлы лежат в одной общей папке, поэтому песня из двух волн не скачивается дважды.
REQUEST_PLAYLIST_ID = "wave_request"
REQUEST_NAME = "Волна по запросу"
MAX_SLOTS = 20
SLOTS = {REQUEST_PLAYLIST_ID: REQUEST_NAME, **{f"{REQUEST_PLAYLIST_ID}{n}": f"{REQUEST_NAME} {n}" for n in range(2, MAX_SLOTS + 1)}}
LASTING = {"starred": ("wave_starred", "Похожее на избранное"), "precise": ("wave_precise", "Точно в моём вкусе"),
           "artists": ("wave_artists", "По списку исполнителей")}
REQUESTS = {**SLOTS, **dict(LASTING.values())}
# Ключ для /api/v1; если задан, заменяет созданный в интерфейсе.
API_ACCESS_KEY = os.environ.get("API_ACCESS_KEY", "").strip()
# Откуда брать сборки плеера для обновления из приложения; пусто — не искать.
APP_REPOSITORY = os.environ.get("APP_REPOSITORY", "ilfirin-cano/wavio-f").strip().strip("/")
AUDIO_EXTS = {".mp3", ".flac", ".ogg", ".opus", ".m4a", ".aac", ".wav", ".aiff", ".wma"}
NAVIDROME_MUSIC_PATH = os.environ.get("NAVIDROME_MUSIC_PATH", "").strip()
NAVIDROME_PLAYLIST_PATH = os.environ.get("NAVIDROME_PLAYLIST_PATH", "").strip()
# Что сканировать в Navidrome: «номер библиотеки:папка», через запятую; пусто — всю библиотеку.
NAVIDROME_SCAN_TARGETS = [part.strip() for part in os.environ.get("NAVIDROME_SCAN_TARGETS", "").split(",") if part.strip()]
NAVIDROME_URL = os.environ.get("NAVIDROME_URL", "").strip().rstrip("/")
NAVIDROME_USERNAME = os.environ.get("NAVIDROME_USERNAME", "").strip()
NAVIDROME_PASSWORD = os.environ.get("NAVIDROME_PASSWORD", "")
SLSKD_DOWNLOADS_PATH = os.environ.get("SLSKD_DOWNLOADS_PATH", "").strip()
DOWNLOAD_DESTINATION_PATH = os.environ.get("DOWNLOAD_DESTINATION_PATH", "").strip()
# Отдельные треки, которые пользователь выбрал сам: папка и плейлист, новые сверху, без автоочистки.
DOWNLOADS_PLAYLIST_ID = "downloads"
DOWNLOADS_PLAYLIST_NAME = "Загрузки"
# Эти плейлисты у каждого пользователя свои: к номеру добавляется номер человека, у владельца сервиса он пустой.
PERSONAL_PLAYLISTS = {WAVE_PLAYLIST_ID: WAVE_NAME, **REQUESTS, DOWNLOADS_PLAYLIST_ID: DOWNLOADS_PLAYLIST_NAME}
# Эти настройки тоже у каждого свои; остальные, в том числе всё о подборе, общие.
PERSONAL_SETTINGS = (
    "wave_forgotten_at", "wave_last_heard", "wave_autofill_tries", "wave_autofill_at", "wave_autofill_portion",
    "wave_run", "wave_from")
RECENT_PLAYLIST_ID = "recent_tracks"
RECENT_PLAYLIST_NAME = "Похожие на недавние прослушивания"
# Перенос готового файла повторяется с растущей паузой, примерно в течение суток.
MAX_MOVE_ATTEMPTS = 34

# Состояния трека, сгруппированные так, как их показывает интерфейс.
SEARCHING = ("searching", "retrying", "sequential_searching")
RUNNING_SEARCHES = ("claimed", *SEARCHING)
DOWNLOADING = ("download_queuing", "download_queued", "downloading")
STATUS_GROUPS = {
    "waiting": ("staged", "queued", "claimed", "retry_wait", "retry_queued", "error_queued", "sequential_queued"),
    "searching": SEARCHING,
    "downloading": DOWNLOADING,
    "downloaded": ("downloaded",),
    "found": ("found",),
    "not_found": ("not_found",),
    "failed": ("error", "download_error"),
}
FINISHED = ("downloaded", "download_error", "not_found", "error", "found")


def personal_id(base, person):
    """Номер личного плейлиста или имя личной настройки человека."""
    return f"{base}-{person}" if person else base


def split_playlist(playlist_id):
    """(какой это плейлист, чей): у общих плейлистов человек пустой."""
    base, _, person = str(playlist_id or "").partition("-")
    return (base, person) if base in PERSONAL_PLAYLISTS else (playlist_id, "")


def is_request(playlist_id):
    return split_playlist(playlist_id)[0] in REQUESTS


def is_wave(playlist_id):
    return is_request(playlist_id) or split_playlist(playlist_id)[0] == WAVE_PLAYLIST_ID


def sql_any(column, *bases):
    """Условие SQL: это один из личных плейлистов bases, чей бы он ни был. Только для постоянных имён из этого файла."""
    return "(" + " OR ".join(f"{column}='{base}' OR {column} GLOB '{base}-*'" for base in bases) + ")"


def sql_requests(column):
    """Условие SQL: это плейлист любой волны по запросу."""
    return f"{column} GLOB 'wave_*'"


def sql_waves(column):
    """Условие SQL: это плейлист любой волны."""
    return f"({sql_requests(column)} OR {sql_any(column, WAVE_PLAYLIST_ID)})"


def sql_list(statuses):
    """Литерал для IN (...): только для постоянных наборов из этого файла."""
    return "(" + ",".join(f"'{status}'" for status in statuses) + ")"
