"""Источники похожих треков для «Волны»: Яндекс.Музыка, Deezer, ListenBrainz и YouTube Music.

Каждый источник получает исполнителя и, если известно, название песни, а возвращает
список словарей artist, title, popularity (None, если источник её не сообщает).
"""
import random
import re
import threading
import time
import unicodedata

import requests

TIMEOUT = 5
CACHE_SECONDS = 24 * 3600
CACHE_LIMIT = 4000
DOWN_SECONDS = 300
USER_AGENT = "SoulseekQueue/1.0"
# Волна по тегу: столько плейлистов читается у источника, не короче скольких треков и сколько песен из них берётся.
TAG_PLAYLISTS, TAG_TRACKS, TAG_LIMIT = 4, 10, 150
LB_ALGORITHM = "session_based_days_9000_session_300_contribution_5_threshold_15_limit_50_skip_30"

UNWANTED = re.compile(
    r"\b(covers?|remix|rmx|karaoke|instrumental|playthrough|remake|live|demo|tribute|mashup|sped up|slowed|nightcore|"
    r"christmas|xmas|santa|jingle|reaction|lesson|tutorial)\b|кавер|ремикс|караоке|минус(овка)?\b(?!\s*[-—])|концерт|акустик|"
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


# Чем занят текущий поток: подбор показывает это пользователю. На отбор не влияет.
current = threading.local()


def say(text):
    report = getattr(current, "report", None)
    if report:
        report(text)


class Limiter:
    """Не больше count запросов за period секунд."""

    def __init__(self, count, period):
        self.gap, self.next, self.lock = period / count, 0.0, threading.Lock()

    def wait(self):
        with self.lock:
            now = time.monotonic()
            at = max(now, self.next)
            self.next = at + self.gap
        if at > now:
            time.sleep(at - now)


cache, cache_lock = {}, threading.Lock()


def cached(key, load):
    now = time.time()
    with cache_lock:
        entry = cache.get(key)
        if entry and now - entry[0] < CACHE_SECONDS:
            return entry[1]
    value = load()
    if value:  # Пустой ответ может быть временным, его не запоминаем.
        with cache_lock:
            if len(cache) >= CACHE_LIMIT:
                cache.clear()
            cache[key] = (now, value)
    return value


def broken_by(exc):
    """Почему не удалось соединиться, понятными словами."""
    text = f"{type(exc).__name__} {exc}"
    for marks, reason in (
            (("NameResolution", "getaddrinfo", "Name or service", "name resolution"), "не определяется адрес сервера, проверьте DNS"),
            (("ProxyError",), "не отвечает прокси"),
            (("CERTIFICATE_VERIFY_FAILED",), "сертификат сервера не принят"),
            (("SSLError", "SSL:"), "обрыв при установке защищённого соединения"),
            (("Connection refused",), "сервер не принимает подключение"),
            (("unreachable", "No route"), "нет маршрута до сервера"),
            (("reset by peer", "RemoteDisconnected", "Connection aborted", "Connection broken"), "соединение оборвано")):
        if any(mark in text for mark in marks):
            return reason
    return type(exc).__name__


def get_json(name, url, params=None, headers=None):
    # Каждый запрос отдельный, без общей сессии: с её cookie Яндекс узнаёт посетителя, и ответы могут меняться.
    headers = {"User-Agent": USER_AGENT, **(headers or {})}
    try:
        try:
            response = requests.get(url, params=params, headers=headers, timeout=TIMEOUT)
        except requests.RequestException:
            response = requests.get(url, params=params, headers=headers, timeout=TIMEOUT)
    except requests.Timeout as exc:
        raise SourceError(f"{name} отвечает слишком долго") from exc
    except requests.RequestException as exc:
        say(f"сбой соединения: {str(exc)[:400]}")
        raise SourceError(f"{name}: нет соединения ({broken_by(exc)})") from exc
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


# Яндекс.Музыка: неофициальный, но открытый без входа каталог.
yandex_limit = Limiter(8, 1)


def yandex_get(path, **params):
    def load():
        yandex_limit.wait()
        data = get_json("Яндекс.Музыка", "https://api.music.yandex.net" + path, params, {"Accept-Language": "ru"})
        return (data or {}).get("result")
    return cached(("yandex", path, tuple(sorted(params.items()))), load) or {}


def yandex_artist(track):
    artists = track.get("artists") or []
    return "" if not artists or artists[0].get("various") else artists[0].get("name") or ""


def yandex_popular(artist, count=20):
    """Песни исполнителя в порядке, который отдаёт Яндекс."""
    say("ищу исполнителя")
    found = (yandex_get("/search", text=artist, type="artist", page=0, nocorrect="false").get("artists") or {}).get("results") or []
    match = same_name(found, artist)
    if not match:
        return []
    tracks = yandex_get(f"/artists/{match[0]['id']}/tracks", **{"page": 0, "page-size": count}).get("tracks") or []
    return [track for track in tracks if wanted(artist, track.get("title"), track.get("version"))]


def yandex_track(item):
    """Песня Яндекса в общем виде или None, если она не подходит."""
    name = yandex_artist(item)
    if not wanted(name, item.get("title"), item.get("version")):
        return None
    likes = max([album.get("likesCount") or 0 for album in item.get("albums") or []], default=0)
    return {"artist": name, "title": clean_title(item["title"]), "popularity": likes, "url": f"https://music.yandex.ru/track/{item['id']}"}


def yandex_similar(artist, title, pick):
    track = None
    if title:
        say(f"ищу песню «{title}»")
        found = (yandex_get("/search", text=f"{artist} {title}", type="track", page=0, nocorrect="false").get("tracks") or {}).get("results") or []
        own = [item for item in found if norm(artist) in [norm(one.get("name")) for one in item.get("artists") or []]]
        track = next((item for item in own if norm(clean_title(item.get("title"))) == norm(clean_title(title))), None)
    if not track:
        popular = yandex_popular(artist)
        track = pick(popular[:10]) if popular else None
    if not track:
        return []
    result = []
    say(f"запрашиваю похожее на «{track['title']}»")
    for item in yandex_get(f"/tracks/{track['id']}/similar").get("similarTracks") or []:
        if found := yandex_track(item):
            result.append(found)
    return result


# Deezer: открытый каталог, лимит около 50 запросов за 5 секунд.
deezer_limit = Limiter(45, 5)


def deezer_get(path, **params):
    def load():
        for _ in range(3):
            deezer_limit.wait()
            data = get_json("Deezer", "https://api.deezer.com" + path, params) or {}
            code = (data.get("error") or {}).get("code")
            if code == 4:
                time.sleep(1.5)
                continue
            return data.get("data") if not code else None
        raise SourceError("Deezer: превышен лимит запросов")
    return cached(("deezer", path, tuple(sorted(params.items()))), load) or []


def deezer_top(artist_id, count=15):
    return [track for track in deezer_get(f"/artist/{artist_id}/top", limit=count)
            if wanted(track["artist"]["name"], track["title"])]


def deezer_artist(artist):
    say(f"ищу исполнителя «{artist}»")
    return max(same_name(deezer_get("/search/artist", q=artist, limit=25), artist), key=lambda item: item.get("nb_fan") or 0, default=None)


def deezer_similar(artist, title, pick):
    found = deezer_artist(artist)
    if not found:
        return []
    result = []
    say("запрашиваю похожих исполнителей")
    for near in deezer_get(f"/artist/{found['id']}/related", limit=20)[:8]:
        say(f"читаю популярные песни «{near['name']}»")
        for track in deezer_top(near["id"])[:4]:
            result.append({"artist": near["name"], "title": clean_title(track["title"]), "popularity": track.get("rank"),
                           "url": track.get("link") or ""})
    # Сначала по одной песне каждого исполнителя: иначе первый сосед займёт весь верх списка.
    order = {}
    for item in result:
        item["turn"] = order[item["artist"]] = order.get(item["artist"], -1) + 1
    return sorted(result, key=lambda item: item.pop("turn"))


# ListenBrainz: открытые наборы данных, токен не нужен.
listenbrainz_limit = Limiter(5, 1)


def listenbrainz_get(url, **params):
    def load():
        listenbrainz_limit.wait()
        return get_json("ListenBrainz", url, params)
    return cached(("listenbrainz", url, tuple(sorted(params.items()))), load) or []


def listenbrainz_similar(artist, title, pick):
    labs = "https://labs.api.listenbrainz.org/"
    if not title:
        popular = youtube_popular(artist)
        if not popular:
            return []
        title = pick(popular[:5])
    say(f"ищу песню «{title}»")
    known = listenbrainz_get(labs + "acr-lookup/json", artist_credit_name=artist, recording_name=title)
    if not known:
        return []
    result, seen = [], set()
    say(f"запрашиваю, что слушают вместе с «{title}»")
    rows = listenbrainz_get(labs + "similar-recordings/json", recording_mbids=known[0]["recording_mbid"], algorithm=LB_ALGORITHM)
    for row in sorted(rows, key=lambda row: -(row.get("score") or 0)):
        name, song = row.get("artist_credit_name"), row.get("recording_name")
        if wanted(name, song) and track_key(name, song) not in seen:
            seen.add(track_key(name, song))
            result.append({"artist": name, "title": clean_title(song), "popularity": None,
                           "url": f"https://listenbrainz.org/track/{row['recording_mbid']}"})
    return result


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


def youtube_popular(artist):
    """Названия песен исполнителя, самые заметные первыми."""
    def load():
        say(f"ищу песни «{artist}» в YouTube Music")
        youtube_limit.wait()
        return youtube().search(artist, filter="songs")
    found = cached(("youtube songs", norm(artist)), lambda: youtube_call(load)) or []
    return [clean_title(item["title"]) for item in found
            if norm(artist) in [norm(one.get("name")) for one in item.get("artists") or []] and wanted(artist, item.get("title"))]


# Приписки в заголовках клипов: с ними песню в Soulseek не найти.
CLIP_TAIL = re.compile(r"\s+(?:\||/{1,2}|•|#).*$|\s*[|•].*$")
CLIP_NOTE = re.compile(
    r"[\s,.:]*\b(?:official\b.*|(?:music|lyrics?)\s+(?:video|audio)\b.*|(?:feat|ft|featuring|prod)\b\.?\s.*|при уч\..*|"
    r"(?:официальн\w+\s+)?(?:клип|видео|аудио)|премьера\b.*)$", re.I)
# Подборки и подписи каналов вместо названия песни.
NOT_A_SONG = re.compile(r"[♥★☆►▶●]|\bcov\b|\b(?:full album|best of|mix|playlist|сборник|лучшие песни|хиты)\b", re.I)


def clip_name(text):
    """Имя или название из заголовка клипа без приписок."""
    text, before = unicodedata.normalize("NFKC", str(text or "")), None
    while text != before:  # Скобки бывают вложенными.
        before, text = text, re.sub(r"\s*[(\[][^()\[\]]*[)\]]", "", text)
    short = CLIP_NOTE.sub("", CLIP_TAIL.sub("", text))
    return (short if norm(short) else text).strip(" -–—|.,\"'«»“”")


def youtube_track(item):
    """Исполнитель и название: у официального аудио они точны, у клипов записаны в заголовке.

    Пустые строки — это не песня.
    """
    author, title = ((item.get("artists") or [{}])[0].get("name") or ""), item.get("title") or ""
    if item.get("videoType") == "MUSIC_VIDEO_TYPE_ATV":
        return author, clean_title(title)
    if item.get("videoType") == "MUSIC_VIDEO_TYPE_PODCAST_EPISODE" or NOT_A_SONG.search(title):
        return "", ""
    parts = re.split(r"\s+[-–—]+\s+", unicodedata.normalize("NFKC", title), maxsplit=1)
    name, song = map(clip_name, parts if len(parts) == 2 else (author, title))
    # «Мельница: Дорога сна» на канале самой группы.
    lead, _, rest = song.partition(":")
    if rest and norm(lead) == norm(name):
        song = clip_name(rest)
    return name, song


def youtube_call(load):
    """Обрыв связи или пустой ответ вместо данных: один повтор с новым подключением."""
    try:
        return load()
    except Exception:
        youtube_local.__dict__.pop("client", None)
    try:
        return load()
    except requests.RequestException as exc:
        raise SourceError("YouTube Music: нет соединения") from exc
    except Exception as exc:  # Формат страниц YouTube меняется без предупреждения.
        raise SourceError(f"YouTube Music: неожиданный ответ ({type(exc).__name__})") from exc


def youtube_radio(artist, title):
    return youtube_call(lambda: youtube_request(artist, title))


def youtube_request(artist, title):
    say(f"открываю радио по «{title}»")
    youtube_limit.wait()
    found = youtube().search(f"{artist} {title}")
    wanted_title = norm(clean_title(title))
    seed = next((item for item in found if item.get("videoId") and item.get("resultType") in ("song", "video")
                 and not UNWANTED.search(item.get("title") or "") and wanted_title in norm(item.get("title"))
                 and norm(artist) in norm(item["title"] + "".join(one["name"] for one in item.get("artists") or []))), None)
    return youtube().get_watch_playlist(videoId=seed["videoId"], radio=True, limit=25)["tracks"][1:] if seed else []


def youtube_similar(artist, title, pick):
    if not title:
        popular = youtube_popular(artist)
        if not popular:
            return []
        title = pick(popular[:5])
    return youtube_found(cached(("youtube", norm(artist), norm(title)), lambda: youtube_radio(artist, title)) or [])


def youtube_found(items):
    result = []
    for item in items:
        name, song = youtube_track(item)
        if item.get("videoId") and wanted(name, song) and not UNWANTED.search(item.get("title") or ""):
            result.append({"artist": name, "title": song, "popularity": None,
                           "url": f"https://music.youtube.com/watch?v={item['videoId']}"})
    return result


def about_tag(title, tag):
    """Говорит ли название плейлиста об этом теге. Русские окончания не важны: «Легенды русского рока» — это «русский рок»."""
    def words(text):
        plain = "".join(letter for letter in unicodedata.normalize("NFKD", str(text or "").casefold()) if not unicodedata.combining(letter))
        return [word for word in re.split(r"[\W_]+", plain) if word]

    def same(word, wanted_word):
        if len(wanted_word) < 3:
            return word == wanted_word
        russian = bool(re.match("[а-я]", wanted_word))
        stem = wanted_word[:-2] if russian and len(wanted_word) > 5 else wanted_word
        return word.startswith(stem) and len(word) - len(wanted_word) <= (4 if russian else 3)
    found, wanted_words = words(title), words(tag)
    found += [first + second for first, second in zip(found, found[1:])]   # «Lo-Fi» — это и «lofi»
    if UNWANTED.search(title or "") and not UNWANTED.search(tag):
        return False
    return bool(wanted_words) and (all(any(same(word, one) for word in found) for one in wanted_words) or "".join(wanted_words) in found)


def yandex_tagged(tag):
    found = (yandex_get("/search", text=tag, type="playlist", page=0, nocorrect="false").get("playlists") or {}).get("results") or []
    for one in tag_playlists(found, tag, lambda item: item.get("trackCount")):
        owner = one.get("uid") or (one.get("owner") or {}).get("uid")
        rows = yandex_get(f"/users/{owner}/playlists/{one['kind']}").get("tracks") or []
        yield [track for row in rows if (track := yandex_track(row.get("track") or {}))]


def deezer_tagged(tag):
    for one in tag_playlists(deezer_get("/search/playlist", q=tag, limit=50), tag, lambda item: item.get("nb_tracks")):
        yield [{"artist": track["artist"]["name"], "title": clean_title(track["title"]), "popularity": track.get("rank"), "url": track.get("link") or ""}
               for track in deezer_get(f"/playlist/{one['id']}/tracks", limit=200) if wanted(track["artist"]["name"], track["title"])]


def youtube_tagged(tag):
    def search():
        youtube_limit.wait()
        return youtube().search(tag, filter="community_playlists")

    def read(playlist_id):
        youtube_limit.wait()
        return youtube().get_playlist(playlist_id, limit=100)["tracks"]
    found = cached(("youtube tag", norm(tag)), lambda: youtube_call(search)) or []
    for one in tag_playlists(found, tag, lambda item: None):
        rows = cached(("youtube playlist", one["browseId"]), lambda: youtube_call(lambda: read(one["browseId"]))) or []
        yield youtube_found(rows)


def tag_playlists(found, tag, size):
    """Несколько случайных плейлистов об этом теге: при каждом подборе разные."""
    right = [one for one in found if about_tag(one.get("title"), tag) and (size(one) or TAG_TRACKS) >= TAG_TRACKS]
    say(f"плейлистов с тегом «{tag}»: {len(right)}")
    return random.sample(right, min(TAG_PLAYLISTS, len(right)))


TAGGED = ("yandex", "deezer", "youtube")   # ListenBrainz отдаёт песни по тегу только с личным токеном


def tagged(source, tag):
    """Песни по тегу из открытых плейлистов: сначала те, что есть сразу в нескольких, остальные в случайном порядке."""
    if source not in TAGGED:
        say("не ищет песни по тегу")
        return []
    say(f"ищу плейлисты с тегом «{tag}»")
    counts, songs = {}, {}
    for tracks in globals()[f"{source}_tagged"](tag):
        for key, item in {track_key(item["artist"], item["title"]): item for item in tracks}.items():
            counts[key] = counts.get(key, 0) + 1
            songs.setdefault(key, item)
    order = sorted(songs, key=lambda key: (-counts[key], random.random()))
    return [songs[key] for key in order[:TAG_LIMIT]]


NAMES = {"yandex": "Яндекс.Музыка", "deezer": "Deezer", "listenbrainz": "ListenBrainz", "youtube": "YouTube Music"}


def own_songs(source, artist, count=50):
    """Песни самого исполнителя, популярные первыми. Умеют только Яндекс и Deezer."""
    if source == "yandex":
        found = [(track, f"https://music.yandex.ru/track/{track['id']}") for track in yandex_popular(artist, count)]
    else:
        match = deezer_artist(artist)
        found = [(track, track.get("link") or "") for track in deezer_top(match["id"], count)] if match else []
    return [{"artist": artist, "title": clean_title(track["title"]), "popularity": -place, "url": url}
            for place, (track, url) in enumerate(found)]


def similar(source, artist, title, pick):
    # Функция ищется при вызове, чтобы тесты могли её подменить.
    return globals()[f"{source}_similar"](artist, title, pick)
