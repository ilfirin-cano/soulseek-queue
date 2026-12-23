"""Источники похожих треков для «Волны»: Яндекс.Музыка, Deezer, ListenBrainz и YouTube Music.

Каждый источник получает исполнителя, название песни (может быть пустым), уровень известности
и число соседних исполнителей, а возвращает список словарей artist, title, url, place и fame.
fame — известность среди остальных советов по той же отправной точке: 1 — самое известное, нет — неизвестно.
place — место песни среди песен её исполнителя: 1 — самая популярная, 0 — наименее, None — неизвестно.
"""
import json
import random
import re
import sqlite3
import threading
import time
import unicodedata
from bisect import bisect_left
from collections import deque
from math import ceil

import requests

from .db import connect

TIMEOUT = 5
CACHE_SECONDS = 7 * 24 * 3600
CACHE_LIMIT = 4000
DOWN_SECONDS = 300
PER_NEIGHBOUR = 4     # песен от каждого соседнего исполнителя
USER_AGENT = "SoulseekQueue/1.0"
LB_ALGORITHM = "session_based_days_9000_session_300_contribution_5_threshold_15_limit_50_skip_30"

UNWANTED = re.compile(
    r"\b(covers?|remix|rmx|karaoke|instrumental|playthrough|remake|live|demo|tribute|mashup|sped up|slowed|nightcore|"
    r"christmas|xmas|santa|jingle|rudolph|reindeer|reaction|lesson|tutorial)\b|кавер|ремикс|караоке|минус(овка)?\b(?!\s*[-—])|концерт|акустик|"
    r"пародия|новогод|рождеств|разбор", re.I)
BRACKETS = re.compile(r"\s*[\(\[].*?[\)\]]")
TRANSLIT = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ж": "zh", "з": "z", "и": "i", "й": "i", "к": "k",
    "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "h",
    "ц": "c", "ч": "ch", "ш": "sh", "щ": "sh", "ъ": "", "ы": "i", "ь": "", "э": "e", "ю": "yu", "я": "ya", "y": "i"})


class SourceError(Exception):
    """Источник не ответил. refused — отказал осознанно, повторять запрос бесполезно."""

    def __init__(self, message, refused=False):
        super().__init__(message)
        self.refused = refused


def norm(text):
    """Ключ сравнения имён: без регистра, знаков, ударений и разницы кириллицы и латиницы."""
    text = str(text or "").casefold().replace("ё", "е").replace("й", "и").translate(TRANSLIT)
    text = "".join(char for char in unicodedata.normalize("NFKD", text) if char.isalnum())
    return text or str(text)


def clean_title(title):
    """Название без пометок в скобках: в Soulseek они чаще мешают поиску."""
    title = str(title or "").strip()
    return BRACKETS.sub("", title).strip(" -–—|\"«»") or title


def same_name(items, name, key=lambda item: item.get("name")):
    """Записи с тем же именем. Точное написание важнее: «Мастер» и Master — разные группы."""
    plain = lambda text: str(text or "").casefold().replace("ё", "е").strip()  # noqa: E731
    exact = [item for item in items if plain(key(item)) == plain(name)]
    return exact or [item for item in items if norm(key(item)) == norm(name)]


def track_key(artist, title):
    return f"{norm(artist)}\0{norm(clean_title(title))}"


def wanted(artist, title, version=""):
    return bool(norm(artist) and norm(clean_title(title))) and not UNWANTED.search(f"{title} {version or ''}")


class Limiter:
    """Не больше count запросов за любые period секунд; первые уходят без пауз."""

    def __init__(self, count, period):
        self.period, self.times, self.lock = period, deque(maxlen=count), threading.Lock()

    def wait(self):
        with self.lock:
            now = time.monotonic()
            full = len(self.times) == self.times.maxlen
            at = max(now, self.times[0] + self.period) if full else now
            self.times.append(at)
        if at > now:
            time.sleep(at - now)


# Чем занят текущий поток: подбор показывает это пользователю.
current = threading.local()


def say(text):
    report = getattr(current, "report", None)
    if report:
        report(text)


# Кэш каталогов: в памяти и в базе, чтобы повторный подбор и перезапуск не начинали всё заново.
cache, unsaved, cache_lock, key_locks = {}, {}, threading.Lock(), {}


def remembered(key):
    with cache_lock:
        entry = cache.get(key)
    if not entry:
        try:
            with connect() as db:
                row = db.execute("SELECT at,value FROM wave_cache WHERE key=?", (key,)).fetchone()
            entry = (row["at"], json.loads(row["value"])) if row else None
        except (sqlite3.Error, ValueError):
            entry = None
        if entry:
            with cache_lock:
                cache[key] = entry
    return entry[1] if entry and time.time() - entry[0] < CACHE_SECONDS else None


def cached(key, load):
    key = json.dumps(key, ensure_ascii=False)
    with cache_lock:
        lock = key_locks.setdefault(key, threading.Lock())
    with lock:  # Одинаковый вопрос из соседних потоков задаётся один раз.
        value = remembered(key)
        if value is None:
            value = load()
            if value:  # Пустой ответ может быть временным, его не запоминаем.
                with cache_lock:
                    if len(cache) >= CACHE_LIMIT:
                        cache.clear()
                    cache[key] = unsaved[key] = (time.time(), value)
    with cache_lock:
        key_locks.pop(key, None)
    return value


def save_cache():
    with cache_lock:
        rows = [(key, at, json.dumps(value, ensure_ascii=False)) for key, (at, value) in unsaved.items()]
        unsaved.clear()
    with connect() as db:
        db.execute("DELETE FROM wave_cache WHERE at<?", (time.time() - CACHE_SECONDS,))
        db.executemany("INSERT OR REPLACE INTO wave_cache(key,at,value) VALUES(?,?,?)", rows)


# Общие соединения: новое рукопожатие на каждый запрос занимало до половины времени.
http = requests.Session()
http.mount("https://", requests.adapters.HTTPAdapter(pool_connections=8, pool_maxsize=40))


def get_json(name, url, params=None, headers=None):
    headers = {"User-Agent": USER_AGENT, **(headers or {})}
    try:
        try:
            response = http.get(url, params=params, headers=headers, timeout=TIMEOUT)
        except requests.Timeout:
            raise
        except requests.RequestException:
            response = http.get(url, params=params, headers=headers, timeout=TIMEOUT)
    except requests.Timeout as exc:
        raise SourceError(f"{name} отвечает слишком долго") from exc
    except requests.RequestException as exc:
        raise SourceError(f"{name}: нет соединения") from exc
    if response.status_code == 451:
        raise SourceError(f"{name} недоступен в стране, где работает приложение", refused=True)
    if response.status_code in (401, 403, 429):
        raise SourceError(f"{name} отказал: HTTP {response.status_code}", refused=True)
    if response.status_code >= 500:
        raise SourceError(f"{name}: сбой на сервере, HTTP {response.status_code}")
    try:
        return response.json() if response.ok else None
    except ValueError as exc:
        raise SourceError(f"{name} прислал не JSON") from exc


def by_level(tracks, level, count=PER_NEIGHBOUR):
    """Выбрать песни исполнителя нужной известности. tracks идут от самой популярной к наименее."""
    unique = {}
    for track in tracks:
        unique.setdefault(norm(clean_title(track["title"])), track)
    size = len(unique)
    places = list(range(size))
    if level == "known":
        chosen = random.sample(places[:10], min(count, size, 10))
    elif level == "rare":
        # Нижняя половина списка, но у исполнителя с парой песен выбирать не из чего.
        half = places[min(size // 2, max(0, size - count)):]
        chosen = random.sample(half, min(count, len(half)))
    else:
        count = min(count, size)
        chosen = [random.randrange(size * part // count, size * (part + 1) // count) for part in range(count)]
        random.shuffle(chosen)
    rows = list(unique.values())
    return [{"artist": rows[index]["artist"], "title": clean_title(rows[index]["title"]), "url": rows[index]["url"],
             "place": 1 - index / max(1, size - 1)} for index in chosen]


def fame_places(items, value):
    """Известность каждого среди соседей, от 0 до 1. Сравнение внутри жанра: русский рок не соперничает с Queen."""
    order = sorted(value(item) for item in items)
    return [bisect_left(order, value(item)) / max(1, len(order) - 1) for item in items]


def in_turn(groups):
    """Сначала по одной песне каждого исполнителя: иначе первый сосед займёт весь верх списка."""
    return [group[turn] for turn in range(max(map(len, groups), default=0)) for group in groups if turn < len(group)]


# Яндекс.Музыка: неофициальный, но открытый без входа каталог.
yandex_limit = Limiter(10, 1)


def yandex_get(keep, path, **params):
    """keep оставляет от ответа только нужное: полный занимает сотни килобайт."""
    def load():
        yandex_limit.wait()
        data = get_json("Яндекс.Музыка", "https://api.music.yandex.net" + path, params, {"Accept-Language": "ru"})
        return keep((data or {}).get("result") or {})
    return cached(["yandex-2", path, sorted(params.items())], load) or []


def yandex_tracks(items):
    result = []
    for item in items or []:
        artists = [artist for artist in item.get("artists") or [] if not artist.get("various")]
        if artists and wanted(artists[0].get("name"), item.get("title"), item.get("version")):
            result.append({"id": item["id"], "title": item["title"], "artist": artists[0]["name"], "artist_id": artists[0].get("id"),
                           "names": [artist.get("name") for artist in artists],
                           "likes": max([album.get("likesCount") or 0 for album in item.get("albums") or []], default=0), "url": f"https://music.yandex.ru/track/{item['id']}"})
    return result


def yandex_songs(artist_id):
    """До 100 песен исполнителя в порядке, который отдаёт Яндекс: от популярных."""
    return yandex_get(lambda result: yandex_tracks(result.get("tracks")), f"/artists/{artist_id}/tracks", **{"page": 0, "page-size": 100})


def yandex_seed(artist, title):
    if title:
        say(f"ищу песню «{title}»")
        found = yandex_get(lambda result: yandex_tracks((result.get("tracks") or {}).get("results")),
                           "/search", text=f"{artist} {title}", type="track", page=0, nocorrect="false")
        for track in found:
            if norm(artist) in map(norm, track["names"]) and norm(clean_title(track["title"])) == norm(clean_title(title)):
                return track
    say("ищу исполнителя")
    found = yandex_get(lambda result: [{"id": item["id"], "name": item.get("name")} for item in (result.get("artists") or {}).get("results") or []],
                       "/search", text=artist, type="artist", page=0, nocorrect="false")
    match = same_name(found, artist)
    songs = yandex_songs(match[0]["id"]) if match else []
    return random.choice(songs[:10]) if songs else None


def yandex_similar(artist, title, level, near):
    seed = yandex_seed(artist, title)
    if not seed:
        return []
    say(f"запрашиваю похожее на «{clean_title(seed['title'])}»")
    found = yandex_get(lambda result: yandex_tracks(result.get("similarTracks")), f"/tracks/{seed['id']}/similar")
    direct = [{"artist": item["artist"], "title": clean_title(item["title"]), "url": item["url"], "place": None, "fame": fame}
              for item, fame in zip(found, fame_places(found, lambda item: item["likes"]))]
    if level == "known":
        return direct
    # «Похожее» почти всегда известное, поэтому за редким идём в списки песен тех же исполнителей.
    artists = {item["artist_id"]: item["artist"] for item in found if item["artist_id"] and norm(item["artist"]) != norm(artist)}
    deep = []
    for artist_id in random.sample(list(artists), min(near, len(artists))):
        say(f"выбираю песни у «{artists[artist_id]}»")
        deep.append(by_level(yandex_songs(artist_id), level))
    return (in_turn(deep) or direct) if level == "rare" else in_turn([in_turn(deep), direct])


# Deezer: открытый каталог, лимит 50 запросов за 5 секунд.
deezer_limit = Limiter(47, 5)


def deezer_get(keep, path, **params):
    def load():
        for _ in range(3):
            deezer_limit.wait()
            data = get_json("Deezer", "https://api.deezer.com" + path, params) or {}
            code = (data.get("error") or {}).get("code")
            if code == 4:
                time.sleep(1.5)
                continue
            return [keep(item) for item in data.get("data") or []] if not code else None
        raise SourceError("Deezer: превышен лимит запросов")
    return cached(["deezer", path, sorted(params.items())], load) or []


def deezer_name(item):
    return {"id": item["id"], "name": item["name"], "fans": item.get("nb_fan") or 0}


def deezer_track(item):
    return {"artist": item["artist"]["name"], "title": item["title"], "url": item.get("link") or ""}


def deezer_songs(artist_id):
    """До 100 песен исполнителя от самой популярной."""
    return [track for track in deezer_get(deezer_track, f"/artist/{artist_id}/top", limit=100) if wanted(track["artist"], track["title"])]


def deezer_artist(artist):
    say(f"ищу исполнителя «{artist}»")
    return max(same_name(deezer_get(deezer_name, "/search/artist", q=artist, limit=25), artist), key=lambda item: item["fans"], default=None)


def deezer_similar(artist, title, level, near):
    found = deezer_artist(artist)
    if not found:
        return []
    say("запрашиваю похожих исполнителей")
    related = deezer_get(deezer_name, f"/artist/{found['id']}/related", limit=20)
    if level == "known":
        # Только более известная половина соседей, иначе в список попадают никому не знакомые группы.
        related = sorted(related, key=lambda item: -item["fans"])[:max(near, ceil(len(related) / 2))]
    else:
        related = related[:12]
    rated = list(zip(related, fame_places(related, lambda item: item["fans"])))
    groups = []
    for item, fame in random.sample(rated, min(near, len(rated))):
        say(f"выбираю песни у «{item['name']}»")
        groups.append([{**track, "fame": fame} for track in by_level(deezer_songs(item["id"]), level)])
    return in_turn(groups)


def deezer_has(artist, title):
    """Есть ли песня в каталоге Deezer: отсев случайных роликов YouTube."""
    return any(norm(item["artist"]) == norm(artist) and norm(clean_title(title)) in norm(item["title"])
               for item in deezer_get(deezer_track, "/search", q=f"{artist} {title}", limit=5))


def famous_song(artist):
    """Песня, от которой отталкиваться, если известен только исполнитель."""
    found = deezer_artist(artist)
    songs = deezer_songs(found["id"]) if found else []
    return clean_title(random.choice(songs[:10])["title"]) if songs else ""


def deeper(direct, artist, level, near):
    """ListenBrainz и YouTube советуют известное; песни нужной редкости берём у тех же исполнителей в Deezer."""
    if level == "known":
        return direct
    names = {norm(item["artist"]): item["artist"] for item in direct[:25] if norm(item["artist"]) != norm(artist)}
    groups = []
    for name in random.sample(list(names.values()), min(near, len(names))):
        found = deezer_artist(name)
        if found:
            say(f"выбираю песни у «{name}»")
            groups.append(by_level(deezer_songs(found["id"]), level))
    return (in_turn(groups) or direct) if level == "rare" else in_turn([in_turn(groups), direct])


# ListenBrainz: открытые наборы данных, токен не нужен.
listenbrainz_limit = Limiter(6, 1)


def listenbrainz_get(method, **params):
    def load():
        listenbrainz_limit.wait()
        rows = get_json("ListenBrainz", f"https://labs.api.listenbrainz.org/{method}/json", params) or []
        return [{key: row.get(key) for key in ("recording_mbid", "artist_credit_name", "recording_name", "score")} for row in rows]
    return cached(["listenbrainz", method, sorted(params.items())], load) or []


def listenbrainz_similar(artist, title, level, near):
    title = title or famous_song(artist)
    if not title:
        return []
    say(f"ищу песню «{title}»")
    known = listenbrainz_get("acr-lookup", artist_credit_name=artist, recording_name=title)
    if not known:
        return []
    say(f"запрашиваю, что слушают вместе с «{title}»")
    result = {}
    rows = listenbrainz_get("similar-recordings", recording_mbids=known[0]["recording_mbid"], algorithm=LB_ALGORITHM)
    for row in sorted(rows, key=lambda row: -(row["score"] or 0)):
        name, song = row["artist_credit_name"], row["recording_name"]
        if wanted(name, song):
            result.setdefault(track_key(name, song), {"artist": name, "title": clean_title(song), "place": None,
                                                      "url": f"https://listenbrainz.org/track/{row['recording_mbid']}"})
    return deeper(list(result.values()), artist, level, near)


# YouTube Music: неофициальный клиент ytmusicapi, без входа.
youtube_local = threading.local()
youtube_limit = Limiter(4, 1)


def youtube():
    if not hasattr(youtube_local, "client"):
        from ytmusicapi import YTMusic

        class Session(requests.Session):
            def request(self, *args, **kwargs):
                kwargs["timeout"] = TIMEOUT
                return super().request(*args, **kwargs)
        youtube_local.client = YTMusic(requests_session=Session())
    return youtube_local.client


def youtube_track(item):
    """Исполнитель и название: у официального аудио они точны, у клипов записаны в заголовке."""
    author, title = ((item.get("artists") or [{}])[0].get("name") or ""), item.get("title") or ""
    if item.get("videoType") == "MUSIC_VIDEO_TYPE_ATV":
        return author, clean_title(title)
    parts = re.split(r"\s+[-–—]+\s+", BRACKETS.sub("", title), maxsplit=1)
    return tuple(part.strip(" \"«»") for part in parts) if len(parts) == 2 else (author, clean_title(title))


def youtube_radio(artist, title):
    try:
        return youtube_request(artist, title)
    except Exception:
        # Обрыв связи или пустой ответ вместо данных: один повтор с новым подключением.
        youtube_local.__dict__.pop("client", None)
    try:
        return youtube_request(artist, title)
    except requests.RequestException as exc:
        raise SourceError("YouTube Music: нет соединения") from exc
    except Exception as exc:  # Формат страниц YouTube меняется без предупреждения.
        raise SourceError(f"YouTube Music: неожиданный ответ ({type(exc).__name__})") from exc


def youtube_request(artist, title):
    say(f"ищу песню «{title}»")
    youtube_limit.wait()
    found = youtube().search(f"{artist} {title}")
    wanted_title = norm(clean_title(title))
    seed = next((item for item in found if item.get("videoId") and item.get("resultType") in ("song", "video")
                 and not UNWANTED.search(item.get("title") or "") and wanted_title in norm(item.get("title"))
                 and norm(artist) in norm(item["title"] + "".join(one["name"] for one in item.get("artists") or []))), None)
    if not seed:
        return []
    say(f"открываю радио по «{title}»")
    return [{"videoId": item.get("videoId"), "title": item.get("title"), "videoType": item.get("videoType"),
             "artists": [{"name": one.get("name")} for one in item.get("artists") or []]}
            for item in youtube().get_watch_playlist(videoId=seed["videoId"], radio=True, limit=25)["tracks"][1:]]


def youtube_similar(artist, title, level, near):
    title = title or famous_song(artist)
    if not title:
        return []
    result = []
    for item in cached(["youtube", norm(artist), norm(title)], lambda: youtube_radio(artist, title)) or []:
        name, song = youtube_track(item)
        if wanted(name, song) and not UNWANTED.search(item.get("title") or ""):
            # Радио YouTube охотно ставит малоизвестное, поэтому в «Известном» оно уступает другим источникам.
            # У официального аудио данные точны, а случайный ролик ещё нужно сверить с каталогом.
            result.append({"artist": name, "title": song, "place": None, "fame": .2, "check": item.get("videoType") != "MUSIC_VIDEO_TYPE_ATV",
                           "url": f"https://music.youtube.com/watch?v={item['videoId']}"})
    return deeper(result, artist, level, near)


def warm(source, artist):
    """Заранее прочитать в кэш то, что понадобится подбору от этого исполнителя. Отдаёт управление после каждого запроса."""
    if source == "yandex":
        yandex_seed(artist, "")
        yield
    elif source == "deezer":
        found = deezer_artist(artist)
        yield
        if found:
            deezer_songs(found["id"])
            yield
            for item in deezer_get(deezer_name, f"/artist/{found['id']}/related", limit=20):
                yield
                deezer_songs(item["id"])


NAMES = {"yandex": "Яндекс.Музыка", "deezer": "Deezer", "listenbrainz": "ListenBrainz", "youtube": "YouTube Music"}


def similar(source, artist, title, level, near):
    # Функция ищется при вызове, чтобы тесты могли её подменить.
    return globals()[f"{source}_similar"](artist, title, level, near)
