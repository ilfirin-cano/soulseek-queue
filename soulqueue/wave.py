"""«Волна»: подбор похожих треков по прослушиваниям и избранному."""
import contextvars
import csv
import io
import json
import logging
import random
import re
import sqlite3
import threading
import time
import typing
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from . import library, navidrome, playlists, portions, prefs, state, wave_sources, waves
from .config import FINISHED, REQUESTS, STATUS_GROUPS, WAVE_NAME, WAVE_PLAYLIST_ID, is_request, split_playlist
from .db import connect, person, save_settings, settings
from .prefs import checked_shares, source_shares, split
from .wave_sources import NAMES, SourceError, norm, track_key

log = logging.getLogger("soulqueue")
PLAYLIST_ID = WAVE_PLAYLIST_ID
PLAYLIST_NAME = WAVE_NAME
NEAR = 8            # от стольких лучших находок волна по запросу расходится дальше
RECENT_SEEDS = 5    # от стольких случайных прослушанных треков подбирается половина пополнения
EXACT_OWN = 25       # столько процентов точной волны — незнакомые песни любимых исполнителей
STARRED_ALBUMS = 10  # из стольких случайных любимых альбомов берётся по песне
RESERVES = ("deezer", "listenbrainz", "youtube")
LEVELS = {"known": "Известное", "mixed": "Вперемешку", "rare": "Редкое"}
SEEDS = 30
WORKERS = 10        # столько отправных точек опрашивается одновременно: первые ответы не ждут запросов обо всех остальных
# Запас спрашивается не обо всех точках: Deezer тратит на каждую до 10 запросов, а ListenBrainz просит не спешить.
RESERVE_SEEDS = {"deezer": 10, "listenbrainz": 10}
HISTORY_SONGS = 500   # столько самых частых и столько же недавних песен читается из Navidrome
ENOUGH = 8          # столько вариантов на одну отправную точку достаточно, чтобы не спрашивать запасные источники
PER_ARTIST = 2
FREQUENT_PLAYS = 3   # частой считается песня, прослушанная хотя бы столько раз
# Точная волна
LOVED_PLAYS = 6       # любимой считается отмеченная песня или прослушанная больше стольких раз
EXACT_SEEDS = {"deezer": 10, "listenbrainz": 20}   # медленные источники спрашиваются не обо всех точках
RANKED = ("listenbrainz", "youtube")     # у этих первые места в ответе означают большую близость
UNRANKED_SCORE = .5   # оценка любого места у остальных
QUICK = 5            # столько треков начатой волны берётся из первых ответов, остальные — после всех
DEADLINE = 40
RUN_SECONDS = 300     # подбор, который идёт дольше, считается зависшим и не мешает следующему
RESERVE_WAIT = 8      # ради скорости медленный запасной источник пропускается
MAX_FAILURES = 4      # столько сбоев подряд отключают источник на DOWN_SECONDS
# Через сколько дней трек может вернуться: показанный, не найденный, скачанный и не прослушанный, прослушанный, пролистанный.
RETURN_DAYS = {"shown": 1, "missing": 3, "unheard": 3, "heard": 5, "skipped": 7}
FREE_DAYS = 14        # к этому дню трек снова равен новым
RETURN_WEIGHT = .2    # во столько раз ниже оценка трека, который только что получил право вернуться
MAX_ARTISTS = 300
MAX_HISTORY = 200000

down, failures, down_lock = {}, {}, threading.Lock()


def artists():
    return [line for line in settings()["wave_artists"].split("\n") if line]


def save_artists(names):
    unique = {}
    for name in names:
        name = " ".join(str(name).split())[:200]
        if norm(name):
            unique.setdefault(norm(name), name)
    if len(unique) > MAX_ARTISTS:
        raise ValueError(f"Можно указать не больше {MAX_ARTISTS} исполнителей.")
    save_settings({"wave_artists": "\n".join(unique.values())})
    return list(unique.values())


# История прослушиваний

def _date(value):
    if isinstance(value, (int, float)) or str(value or "").strip().isdigit():
        number = float(value)
        return number / 1000 if number > 1e11 else number
    for pattern in ("%d %b %Y %H:%M", "%d %b %Y, %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return time.mktime(time.strptime(str(value).strip(), pattern))
        except ValueError:
            continue
    return 0


def _json_rows(text):
    try:
        data = json.loads(text)
    except ValueError:
        data = [json.loads(line) for line in text.splitlines() if line.strip()]
    if isinstance(data, dict):
        data = next((value for value in data.values() if isinstance(value, list)), [data])
    for item in data:
        if not isinstance(item, dict):
            continue
        meta = item.get("track_metadata") if isinstance(item.get("track_metadata"), dict) else item
        artist = meta.get("artist_name") or meta.get("artist") or meta.get("artistName") or meta.get("master_metadata_album_artist_name")
        if isinstance(artist, dict):
            artist = artist.get("name") or artist.get("#text")
        date = item.get("listened_at") or item.get("date") or item.get("ts") or item.get("endTime")
        if isinstance(date, dict):
            date = date.get("uts")
        yield (artist, meta.get("track_name") or meta.get("track") or meta.get("trackName") or meta.get("name")
               or meta.get("title") or meta.get("master_metadata_track_name"), date)


def _csv_rows(text):
    first = text.split("\n", 1)[0]
    delimiter = max(",;\t", key=first.count)
    rows = csv.reader(io.StringIO(text), delimiter=delimiter)
    header = [cell.strip().casefold().replace(" ", "_") for cell in first.replace('"', "").split(delimiter)]
    column = lambda *names: next((header.index(name) for name in names if name in header), None)  # noqa: E731
    artist, title = column("artist", "artist_name", "исполнитель"), column("track", "track_name", "title", "name", "song", "трек", "название")
    date = column("uts", "timestamp", "listened_at", "date", "utc_time", "time", "дата")
    if artist is not None and title is not None:
        next(rows)
    else:
        # Обычная выгрузка Last.fm без заголовка: исполнитель, альбом, трек, дата.
        artist, title, date = 0, 2, 3
    for row in rows:
        if len(row) > max(artist, title):
            yield row[artist], row[title], row[date] if date is not None and len(row) > date else 0
        elif len(row) == 2:
            yield row[0], row[1], 0


def _text_rows(text):
    for line in text.splitlines():
        parts = re.split(r"\s+[-–—]\s+", line.strip(), maxsplit=1)
        if len(parts) == 2:
            yield parts[0], parts[1], 0


def parse_history(text):
    """Прочитать выгрузку: JSON или JSONL ListenBrainz и Spotify, CSV Last.fm или строки «Исполнитель - Название»."""
    text = text.lstrip("\ufeff").strip()
    first = text.split("\n", 1)[0]
    if text[:1] in ("{", "["):
        rows = _json_rows(text)
    elif any(first.count(mark) >= 2 for mark in ",;\t") or re.match(r'"?(artist|исполнитель)', first, re.I):
        rows = _csv_rows(text)
    else:
        rows = _text_rows(text)
    plays = {}
    try:
        for artist, title, date in rows:
            artist, title = " ".join(str(artist or "").split())[:300], " ".join(str(title or "").split())[:300]
            if not norm(artist) or not norm(title):
                continue
            entry = plays.setdefault(track_key(artist, title), [artist, title, 0, 0])
            entry[2] += 1
            entry[3] = max(entry[3], _date(date))
            if len(plays) > MAX_HISTORY:
                raise ValueError("Слишком большой файл истории.")
    except (ValueError, csv.Error) as exc:
        raise ValueError(f"Не удалось прочитать файл: {exc}") from exc
    if not plays:
        raise ValueError("В файле не нашлось прослушиваний. Подойдёт выгрузка Last.fm (CSV), ListenBrainz (JSON) "
                         "или строки «Исполнитель - Название».")
    return plays


def import_history(text):
    """Заменить загруженную историю, чтобы повторная загрузка файла не удваивала счётчики."""
    plays = parse_history(text)
    with connect() as db:
        db.execute("DELETE FROM wave_history")
        db.executemany("INSERT INTO wave_history(key,artist,title,plays,last_played) VALUES(?,?,?,?,?)",
                       [(key, *entry) for key, entry in plays.items()])
    return len(plays)


def history_size():
    with connect() as db:
        return db.execute("SELECT COUNT(*) FROM wave_history").fetchone()[0]


def clear_history():
    with connect() as db:
        db.execute("DELETE FROM wave_history")


navidrome_cache = {}   # {человек: что прочитано из Navidrome, когда и с какой ошибкой}


def forget_navidrome():
    navidrome_cache.clear()
    navidrome.sessions.clear()
    portions.lookup.update(next=0.0, error=None)
    state.navidrome_status = {"state": "wait", "error": None}
    state.navidrome_check_event.set()


def navidrome_history():
    """Самые частые, недавние и любимые песни Navidrome."""
    if not navidrome.configured():
        return []
    cached = navidrome_cache.setdefault(person.get(), {"at": 0.0, "songs": [], "error": None})
    age = time.time() - cached["at"]
    if cached["error"] and age < 60:
        raise RuntimeError(cached["error"])
    if not cached["error"] and age < 600:
        return cached["songs"]
    try:
        songs = _read_navidrome()
    except Exception as exc:
        cached.update(at=time.time(), songs=[], error=str(exc))
        raise
    cached.update(at=time.time(), songs=songs, error=None)
    return songs


def _read_navidrome():
    songs = {}

    def add(song):
        artist, title = song.get("artist"), song.get("title")
        if not artist or not title:
            return
        played = _date(str(song.get("playDate") or song.get("played") or "")[:19].replace("T", " "))
        songs[track_key(artist, title)] = (artist, title, int(song.get("playCount") or 0), played)

    for song in navidrome.played_songs(HISTORY_SONGS):
        add(song)
    for song in navidrome.navidrome_call("getStarred2", wait_seconds=8).get("starred2", {}).get("song") or []:
        add(song)
    return list(songs.values())


# Подбор

class Seed(tuple):
    """Отправная точка (исполнитель, название), которая помнит, откуда взялась: это видно в логах. В остальном — обычная пара."""
    origin = None

    def __new__(cls, artist, title, origin=None):
        seed = super().__new__(cls, (artist, title))
        seed.origin = origin
        return seed


def history_share():
    """Доля отправных точек из прослушиваний, в процентах."""
    return max(0, min(100, int(settings()["wave_history_share"])))


def choose_seeds(history, favourites, share=60, count=SEEDS):
    """Отправные точки: share процентов — недавнее, случайное и частое из истории, остальное — избранное.

    Если частых песен не хватает, их места остаются пустыми: песня, включённая раз-другой, о вкусе не говорит.
    Исполнители не повторяются, пока их хватает. Если не хватает истории или избранного, список дополняет другая часть. Порядок случайный: первые треки
    начатой волны берутся из первых ответов, и доля не должна от этого меняться.
    """
    chosen, used, empty = [], set(), 0

    def take(seed, again=False):
        if norm(seed[0]) and (norm(seed[0]) not in used or again and seed not in chosen):
            used.add(norm(seed[0]))
            chosen.append(seed)

    pools, frequent = [], []

    def take_history(wanted, keep_empty):
        nonlocal empty
        while len(chosen) + empty < wanted and any(pools):
            for rows, origin in zip(pools, ("недавно прослушанное", "случайное из прослушанного", "часто слушаете")):
                before = len(chosen)
                while rows and len(chosen) == before and before + empty < wanted:
                    artist, title, *_ = row = rows.pop()
                    take(Seed(artist, title, ", ".join([origin, *row[4:]])))
                if keep_empty and rows is frequent and len(chosen) == before and before + empty < wanted:
                    empty += 1

    if history:
        best = sorted((row for row in history if row[2] >= FREQUENT_PLAYS), key=lambda row: -row[2])[:100]
        recent = sorted(history, key=lambda row: -row[3])[:100]
        pools = [random.sample(rows, len(rows)) for rows in (recent, history[:5000], best)]
        frequent = pools[-1]
        if share:
            take_history(max(1, round(count * share / 100)), True)
    favourites = by_turns(favourites)
    for again in (False, True):
        for seed in favourites:
            if len(chosen) + empty < count:
                take(seed, again)
    take_history(count, False)
    random.shuffle(chosen)
    return chosen


def saved_levels():
    try:
        saved = json.loads(settings()["wave_levels"])
    except ValueError:
        saved = {}
    return {kind: saved.get(kind) if saved.get(kind) in LEVELS else "known" for kind in KINDS}


def saved_level(about=None):
    """Известность, выбранная для волны о about; без него — для «Моей волны»."""
    kind = about.get("kind") if isinstance(about, dict) else "wave"
    return saved_levels().get(kind, "known")


def catalog():
    """Волны для плеера. Пробные остаются в веб-интерфейсе."""
    levels = saved_levels()
    return [{"kind": kind.id, "title": kind.title, "description": kind.description, "section": kind.section, "level": levels[kind.id],
             "source_shares": prefs.own_shares(kind.id), **({"own_share": prefs.own_share()} if kind.id == "artist" else {})}
            for kind in KINDS.values() if kind.section != "test"]


def tune(kind, values):
    """Запомнить настройки вида волны: известность, свои доли источников, долю песен исполнителя. При ошибке не меняется ничего."""
    if kind not in KINDS or KINDS[kind].section == "test":
        raise ValueError("Такой волны нет.")
    saved = {}
    if "level" in values:
        if values["level"] not in LEVELS:
            raise ValueError("Неизвестная настройка известности.")
        saved["wave_levels"] = json.dumps({**saved_levels(), kind: values["level"]})
    if "source_shares" in values:
        saved["wave_kind_shares"] = prefs.packed_own_shares(kind, values["source_shares"])
    if "own_share" in values:
        if kind != "artist":
            raise ValueError("Доля песен исполнителя есть только у волны по исполнителю.")
        saved["wave_own_share"] = prefs.checked_number(prefs.OWN_SHARE, values["own_share"])
    if not saved:
        raise ValueError("Передайте level, source_shares или own_share.")
    save_settings(saved)


def kind_of(about):
    return KINDS[about["kind"] if about else "wave"]


def checked_about(about):
    """О чём волна: None — «Моя волна», иначе словарь kind, artist, title, у волны по тегу ещё tag; лишнее для этого вида остаётся пустым."""
    if about is None:
        return None
    kind = KINDS.get(str(about.get("kind"))) if isinstance(about, dict) else None
    if not kind or kind.section == "main":
        raise ValueError("Волна бывает точной (precise), по треку (track), исполнителю (artist), тегу (tag) или избранному (starred).")
    given = {name: " ".join(str(about.get(name) or "").split())[:300] if name in kind.asks else "" for name in ("artist", "title")}
    for name, problem in (("artist", "Укажите исполнителя."), ("title", "Укажите название трека.")):
        if name in kind.asks and not norm(given[name]):
            raise ValueError(problem)
    if "tag" in kind.asks:
        given["tag"] = " ".join(str(about.get("tag") or "").split()).lstrip("# ")[:100]
        if not norm(given["tag"]):
            raise ValueError("Укажите тег.")
    return {"kind": kind.id, **given}


def about_text(about):
    kind = kind_of(about)
    if "tag" in kind.asks:
        return f"Волна по тегу «{about['tag']}»"
    return f"Волна по «{label((about['artist'], about['title']))}»" if kind.asks else f"Волна «{kind.title}»"


def name_of(playlist_id):
    """Название плейлиста волны того, для кого идёт работа."""
    return playlists.own_name(REQUESTS.get(split_playlist(playlist_id)[0], PLAYLIST_NAME))


def playlist_of(about):
    """(номер, название) плейлиста, который достанется волне о about у того, для кого идёт работа."""
    if about:
        with running_lock:
            playlist_id = place_for(about)
    else:
        playlist_id = playlists.own_id(PLAYLIST_ID)
    return playlist_id, name_of(playlist_id)


def place_for(about):
    """Вызывается под running_lock: волны, которые подбираются, но ещё ничего не прислали, тоже занимают места."""
    return waves.choose(about, {playlist_id: one["about"] for playlist_id, one in running.items()})


def favourites():
    """(избранное, ключи любимых песен): любимые песни, исполнители и по песне из любимых альбомов."""
    if not navidrome.configured():
        return [], set()
    try:
        starred = navidrome.navidrome_call("getStarred2", wait_seconds=8).get("starred2") or {}
        albums = starred.get("album") or []
        songs = [Seed(song.get("artist"), song.get("title"), "любимая песня") for song in starred.get("song") or []]
        found = songs + [Seed(artist.get("name"), "", "любимый исполнитель") for artist in starred.get("artist") or []]
        for album in random.sample(albums, min(STARRED_ALBUMS, len(albums))):
            tracks = (navidrome.navidrome_call("getAlbum", wait_seconds=8, id=album["id"]).get("album") or {}).get("song") or []
            if tracks:
                song = random.choice(tracks)
                found.append(Seed(song.get("artist"), song.get("title"), "песня из любимого альбома"))
    except RuntimeError as exc:
        raise ValueError(f"Избранное прочитать не удалось: {exc}") from exc
    return found, {track_key(artist, title) for artist, title in songs if artist and title}


def starred_seeds():
    if not navidrome.configured():
        raise ValueError("Избранное хранится в Navidrome. Подключите его в «Настройках».")
    found, loved = favourites()
    if not (seeds := by_turns(found)):
        raise ValueError("В избранном Navidrome пока ничего нет. Отметьте любимые песни, альбомы или исполнителей.")
    return seeds, loved


def by_turns(found):
    """До SEEDS случайных точек по кругу: сначала все исполнители по одному разу, потом вторые песни тех же."""
    lanes = {}
    for seed in random.sample(found, len(found)):
        artist, title = seed
        if norm(artist):
            lanes.setdefault(norm(artist), {})[Seed(artist, title or "", getattr(seed, "origin", None))] = True
    lanes, seeds = [list(lane) for lane in lanes.values()], []
    while any(lanes) and len(seeds) < SEEDS:
        seeds += [lane.pop() for lane in lanes if lane]
    return seeds[:SEEDS]


def loved_songs(history):
    """Любимые песни из Navidrome и прослушанные больше LOVED_PLAYS раз: {ключ: (исполнитель, название)}."""
    problem, starred = None, []
    if navidrome.configured():
        try:
            starred = (navidrome.navidrome_call("getStarred2", wait_seconds=8).get("starred2") or {}).get("song") or []
        except RuntimeError as exc:
            problem = exc
    songs = [Seed(row[0], row[1], ", ".join([f"прослушана больше {LOVED_PLAYS} раз", *row[4:]])) for row in history if row[2] > LOVED_PLAYS]
    songs += [Seed(song.get("artist"), song.get("title"), "любимая песня") for song in starred]
    loved = {track_key(*seed): seed for seed in songs if norm(seed[0]) and norm(seed[1])}
    if not loved and problem:
        raise ValueError(f"Избранное прочитать не удалось: {problem}")
    if not loved:
        raise ValueError(f"Точной волне нужны любимые песни: отметьте их в Navidrome или послушайте какие-нибудь больше {LOVED_PLAYS} раз.")
    return loved


def disliked_artists():
    """Во сколько раз понизить оценку исполнителей, чьи песни из волн пролистывают чаще, чем слушают."""
    balance = {}
    for artist, _, kind, _ in _events([]):
        if kind in ("skipped", "heard"):
            balance[norm(artist)] = balance.get(norm(artist), 0) + (1 if kind == "skipped" else -1)
    return {artist: max(.4, 1 - .2 * extra) for artist, extra in balance.items() if extra > 0}


def label(seed):
    return " — ".join(part for part in seed if part)


class Memory(typing.NamedTuple):
    """Что волна помнит о треках: banned не предлагаются, early — только если больше нечего (с временем события),
    weights — во сколько раз понижена оценка, familiar — уже прослушанные."""
    banned: set
    early: dict
    weights: dict
    familiar: set


class Job:
    """Ход одного подбора: что делается сейчас, что уже сделано и что ответил каждый источник."""

    def __init__(self, about=None, playlist_id=None):
        self.playlist_id = playlist_id or playlist_of(about)[0]
        self.lock, self.started, self.stage = threading.Lock(), time.monotonic(), "Начинаю"
        self.log, self.active = [], {}
        # Строки подробного лога, ещё не записанные в базу.
        self.trace = []
        # Всё, что прислали источники, и сведения, по которым видно, почему трек не выбран.
        self.offers, self.considered = [], set()
        self.memory, self.chosen = Memory(set(), {}, {}, set()), None
        self.familiar_limit, self.lift = None, True
        # Для подбора с немедленным поиском: что уже передано в очередь и чем всё закончилось.
        self.items, self.done, self.error, self.result = [], False, None, None
        self.reserve_left = dict(RESERVE_SEEDS)
        self.rows = {name: {"name": title, "asked": 0, "answered": 0, "tracks": 0, "error": None} for name, title in NAMES.items()}
        self.origins = {}   # откуда взялась каждая отправная точка
        # Точная волна: оценка по близости, и во сколько раз она ниже у исполнителей, которых пролистывают.
        self.exact, self.artist_weights = False, {}

    def seconds(self):
        return round(time.monotonic() - self.started, 1)

    def named(self, seeds):
        """Отправные точки для лога: у каждой в скобках, откуда она."""
        self.origins.update({seed: seed.origin for seed in seeds if getattr(seed, "origin", None)})
        return ", ".join(f"{label(seed)} ({self.origins[seed]})" if seed in self.origins else label(seed) for seed in seeds)

    def note(self, text):
        with self.lock:
            self.log.append({"at": self.seconds(), "text": text})
            self.trace.append((time.time(), text))

    def detail(self, text):
        """Строка только для подробного лога."""
        with self.lock:
            self.trace.append((time.time(), text))

    def flush(self):
        """Записать подробный лог в базу одним разом: отдельная запись каждой строки тормозила бы подбор."""
        with self.lock:
            rows, self.trace = self.trace, []
        if not rows:
            return
        try:
            with connect() as db:
                db.executemany("INSERT INTO wave_log(at,text) VALUES(?,?)", rows)
        except sqlite3.Error as exc:
            log.warning("Could not save wave log: %s", exc)

    def consider(self, found):
        self.considered.update(track_key(item["artist"], item["title"]) for items in found.values() for item in items)

    def begin(self, stage):
        self.stage = stage
        self.note(stage)

    def may_ask(self, reserve):
        """Можно ли спросить запасной источник ещё об одной отправной точке."""
        with self.lock:
            left = self.reserve_left.get(reserve, 1)
            if reserve in self.reserve_left:
                self.reserve_left[reserve] = left - 1
        return left > 0

    def sources(self):
        return [dict(row) for row in self.rows.values() if row["asked"] or row["error"]]

    def offers_found(self):
        with self.lock:
            return any(found for _, _, found in self.offers)

    def snapshot(self):
        with self.lock:
            return {"stage": self.stage, "seconds": self.seconds(), "active": list(self.active.values()),
                    "sources": self.sources(), "log": list(self.log), "items": list(self.items), "playlist_id": self.playlist_id,
                    "done": self.done, "error": self.error, "result": self.result}

    def fail(self, source, seed, reason):
        with self.lock:
            repeated, self.rows[source]["error"] = self.rows[source]["error"] == reason, reason
        if not repeated:
            self.note(f"{reason} (запрос по «{self.named([seed])}»)")
        return []

    def ask(self, source, artist, title, load=None):
        """Спросить источник о похожем или, если передано load, выполнить другой запрос к нему."""
        seed = (artist, title)
        with down_lock:
            until, reason = down.get(source, (0, None))
        if until > time.time():
            return self.fail(source, seed, reason)
        started, key = time.monotonic(), (source, seed)
        prefix = f"{NAMES[source]} · {self.named([seed])}: "

        def show(text):
            with self.lock:
                self.active[key] = prefix + text
            self.detail(prefix + text)
        wave_sources.current.report = show
        show("отправляю запрос")
        with self.lock:
            self.rows[source]["asked"] += 1
        try:
            found = load() if load else wave_sources.tagged(source, title) if not artist else wave_sources.similar(source, artist, title, random.choice)
        except SourceError as exc:
            log.warning("Wave source failed: %s", exc)
            with down_lock:
                failures[source] = failures.get(source, 0) + 1
                if exc.refused or failures[source] >= MAX_FAILURES:
                    down[source] = (time.time() + wave_sources.DOWN_SECONDS, str(exc))
                    failures[source] = 0
            return self.fail(source, seed, str(exc))
        except Exception as exc:
            # Неожиданный ответ об одной песне не должен отменять весь подбор.
            log.exception("Wave source %s failed", source)
            return self.fail(source, seed, f"{NAMES[source]}: неожиданный ответ ({type(exc).__name__})")
        finally:
            wave_sources.current.report = None
            with self.lock:
                self.active.pop(key, None)
                self.rows[source]["answered"] += 1
        with down_lock:
            failures[source] = 0
        with self.lock:
            self.rows[source]["tracks"] += len(found)
            self.offers.append((seed, source, found))
        self.note(f"{prefix}вариантов {len(found)}, {time.monotonic() - started:.1f} с")
        if found:
            self.detail(f"{prefix}{'; '.join(label((item['artist'], item['title'])) for item in found)}")
        return found

    def variants(self):
        """Все варианты всех источников с итогом отбора; None, пока подбор не закончен."""
        if self.chosen is None:
            return None
        with self.lock:
            offers = list(self.offers)
        merged = {}
        for seed, source, found in offers:
            for place, item in enumerate(found):
                entry = merged.setdefault(track_key(item["artist"], item["title"]), {
                    "artist": item["artist"], "title": item["title"], "url": item["url"], "seeds": [], "sources": [], "place": place})
                entry["place"] = min(entry["place"], place)
                for name, value in (("seeds", label(seed)), ("sources", NAMES[source])):
                    if value not in entry[name]:
                        entry[name].append(value)
        per_artist = {}
        for key in self.chosen:
            artist = key.split("\0")[0]
            per_artist[artist] = per_artist.get(artist, 0) + 1

        full = self.familiar_limit is not None and len(self.memory.familiar.intersection(self.chosen)) >= self.familiar_limit

        def outcome(key):
            if key in self.chosen:
                return "chosen"
            if self.familiar_limit == 0 and key in self.memory.familiar:
                return "familiar"
            if key in self.memory.banned:
                return "owned"
            if key not in self.considered:
                return "late"
            if key in self.memory.early:
                return "shown"
            if per_artist.get(key.split("\0")[0], 0) >= PER_ARTIST:
                return "artist"
            return "familiar" if key in self.memory.familiar and full else "spare"
        for key, entry in merged.items():
            entry["outcome"] = outcome(key)
        order = list(OUTCOMES)
        rows = sorted(merged.values(), key=lambda row: (order.index(row["outcome"]), -len(row["seeds"]), row.pop("place")))
        return [{**row, "reason": OUTCOMES[row["outcome"]]} for row in rows]


# Чем закончился отбор варианта, в порядке показа.
OUTCOMES = {
    "chosen": "Выбраны",
    "spare": "Не вошли в список",
    "artist": f"Не вошли: уже выбрано {PER_ARTIST} трека этого исполнителя",
    "familiar": "Не вошли: уже прослушанных в списке достаточно",
    "shown": "Недавно уже были, вернутся через несколько дней",
    "owned": "Сейчас в плейлисте или очереди либо были там меньше суток назад",
    "late": "Пришли, когда список был уже собран",
}
jobs, jobs_lock, latest = {}, threading.Lock(), None
LOG_PAGE = 500          # столько строк постоянного лога отдаётся за раз
FULL_LOG = 3000         # столько последних строк подробного: он перечитывается целиком, а очередь бывает длинной


def start_job(key, about=None, playlist_id=None):
    """Новый подбор. Подробный лог начинается заново, постоянный продолжается."""
    global latest
    clear_log()
    job = latest = Job(about, playlist_id)
    if key:
        with jobs_lock:
            jobs[key] = job
            while len(jobs) > 20:
                jobs.pop(next(iter(jobs)))
    return job


def place_of(key):
    """Плейлист, в который складывает треки подбор key, или None, если подбор уже забыт."""
    with jobs_lock:
        job = jobs.get(key)
    return job.playlist_id if job else None


def progress(key):
    with jobs_lock:
        job = jobs.get(key)
    return job.snapshot() if job else None


def variants(key):
    with jobs_lock:
        job = jobs.get(key)
    return job.variants() if job else None


def log_event(status, text, at=None):
    """Строка лога не от подбора: обращение по API («api») или автопополнение («auto»)."""
    if status == "api" and person.get():
        text = f"{playlists.own_name('Пользователь')}: {text}"
    try:
        with connect() as db:
            # Строки о треках пишет сама база, а её часы округляют вниз до миллисекунды.
            db.execute("INSERT INTO wave_log(at,status,text) VALUES(?,?,?)", (at - .002 if at else time.time(), status, text))
    except sqlite3.Error as exc:
        log.warning("Could not save wave log: %s", exc)


def full_log():
    """Подробный лог: последний подбор и всё, что с его начала искалось и скачивалось."""
    if latest:
        latest.flush()
    with connect() as db:
        return [dict(row) for row in db.execute("""SELECT * FROM (SELECT id,at,status,track,text FROM wave_log
            WHERE id>? ORDER BY id DESC LIMIT ?) ORDER BY at,id""", (int(settings()["wave_log_from"]), FULL_LOG))]


def history_log(before=None, limit=LOG_PAGE):
    """Страница постоянного лога, новые строки сверху: (строки, есть ли более ранние)."""
    if latest:
        latest.flush()
    with connect() as db:
        rows = db.execute("SELECT id,at,status,track,text FROM wave_log WHERE id>? AND (? IS NULL OR id<?) ORDER BY id DESC LIMIT ?",
                          (int(settings()["wave_history_log_from"]), before, before, limit + 1)).fetchall()
    return [dict(row) for row in rows[:limit]], len(rows) > limit


def clear_log(history=False):
    """Очистить подробный лог или, при history, постоянный. Другой лог при этом не меняется.

    Из базы удаляются только строки, которых больше нет ни в одном из них.
    """
    if latest:
        latest.flush()
    with connect() as db:
        db.execute("""UPDATE settings SET value=COALESCE((SELECT seq FROM sqlite_sequence WHERE name='wave_log'),0) WHERE key=?""",
                   ("wave_history_log_from" if history else "wave_log_from",))
        db.execute("""DELETE FROM wave_log WHERE id<=(SELECT MIN(CAST(value AS INTEGER)) FROM settings
            WHERE key IN ('wave_log_from','wave_history_log_from'))""")


def collect(seed, source, report, pool):
    """Кандидаты для одной отправной точки. В режиме auto запасные источники нужны, только если Яндекса мало."""
    if source != "auto":
        return {source: report.ask(source, *seed)}
    found = {"yandex": report.ask("yandex", *seed)}
    if len(found["yandex"]) < ENOUGH:
        tasks = {name: pool.submit(report.ask, name, *seed) for name in RESERVES if report.may_ask(name)}
        wait(tasks.values(), timeout=RESERVE_WAIT)
        found.update({name: task.result() for name, task in tasks.items() if task.done()})
    return found


def closeness(source, index, item):
    """Насколько место в ответе говорит о близости: у Яндекса и Deezer порядок об этом не говорит."""
    if source not in RANKED:
        return UNRANKED_SCORE
    return .4 + .6 * item["match"] if item.get("match") is not None else 1 / (1 + index / 10)


def rank(results, level, exact=False):
    """Объединить ответы: выше треки, которые советуют несколько источников или отправных точек.

    При exact каждый следующий совет весит почти столько же, сколько первый, а известность едва заметна.
    """
    popularity = {}
    for _, found in results:
        for source, items in found.items():
            popularity.setdefault(source, set()).update(item["popularity"] for item in items if item["popularity"] is not None)
    places = {source: {value: index / max(1, len(values) - 1) for index, value in enumerate(sorted(values))}
              for source, values in popularity.items()}
    merged = {}
    for seed, found in results:
        for source, items in found.items():
            for index, item in enumerate(items):
                score = closeness(source, index, item) if exact else 1 / (1 + index / 10)
                place = places[source].get(item["popularity"], .5)
                if level != "mixed":
                    known = place if level == "known" else 1 - place
                    score *= .9 + .2 * known if exact else .3 + 1.4 * known
                entry = merged.setdefault(track_key(item["artist"], item["title"]), {**item, "scores": [], "seeds": [], "sources": []})
                # Deezer на все песни исполнителя отвечает одинаково: это один совет, а не несколько.
                voice = (source, norm(seed[0]))
                if source != "deezer" or voice not in entry.setdefault("voices", set()):
                    entry["scores"].append(score)
                    entry.setdefault("voices", set()).add(voice)
                if seed not in entry["seeds"]:
                    entry["seeds"].append(seed)
                if source not in entry["sources"]:
                    entry["sources"].append(source)
    for entry in merged.values():
        entry.pop("voices")
        scores = sorted(entry.pop("scores"), reverse=True)
        if exact:
            entry["score"] = (scores[0] + .8 * sum(scores[1:6])) * (1 + .25 * (len(entry["sources"]) - 1)) * random.uniform(.9, 1.1)
        else:
            entry["score"] = (scores[0] + .3 * sum(scores[1:4])) * random.uniform(.8, 1.2)
    return merged


def _track_name(title):
    """(исполнитель, название) из строки очереди или None, если разделителя в ней нет."""
    parts = re.split(r"\s+[-–—]\s+", title, maxsplit=1)
    return tuple(parts) if len(parts) == 2 else None


def _events(history, playlist_id=None):
    """Всё, что мешает треку вернуться в волну этого плейлиста: (исполнитель, название, причина, когда случилось).

    Причина held действует, пока трек лежит в «Моей волне», в самой этой волне или в очереди, остальные — см. RETURN_DAYS.
    Трек из другой волны по запросу придержан, только пока её слушают: таких волн несколько, и давно забытая
    не должна запрещать свои треки всем остальным.
    """
    active = {one.playlist_id: one.active for one in waves.listing()}
    forgotten = float(settings()["wave_forgotten_at"])
    found = [(row[0], row[1], "heard", row[3]) for row in history]

    def add(title, kind, at=0):
        if name := _track_name(title):
            found.append((*name, kind, at))
    with connect() as db:
        for row in db.execute("SELECT title,status,created,updated,playlist_id FROM tracks WHERE created>?", (forgotten,)):
            if split_playlist(row["playlist_id"])[1] != person.get():
                continue
            if row["status"] in STATUS_GROUPS["not_found"] + STATUS_GROUPS["failed"]:
                add(row["title"], "missing", row["updated"])
            elif row["status"] in FINISHED:
                add(row["title"], "unheard", row["created"])
            else:
                add(row["title"], "held")
        # У записи плейлиста важно, когда добавлен сам трек, а не когда докачался файл.
        for row in db.execute("""SELECT e.* FROM playlist_entries e LEFT JOIN tracks t ON t.id=e.track_id
                WHERE COALESCE(t.created,e.created)>?""", (forgotten,)):
            if split_playlist(row["playlist_id"])[1] != person.get():
                continue
            requested = is_request(row["playlist_id"]) and row["playlist_id"] != playlist_id
            if not row["removed_at"] and (row["playlist_id"] == playlist_id or split_playlist(row["playlist_id"])[0] == PLAYLIST_ID):
                add(row["title"], "held")
            elif row["heard_at"]:
                add(row["title"], "heard", row["heard_at"])
            elif row["skipped_at"]:
                add(row["title"], "skipped", row["skipped_at"])
            else:
                at = row["removed_at"] or (active.get(row["playlist_id"], 0) if requested else 0)
                add(row["title"], "unheard", max(row["created"], at))
    return found


def _shown():
    with connect() as db:
        return db.execute("SELECT key,artist,title,shown FROM wave_shown WHERE person=?", (person.get(),)).fetchall()


def _limits(kind, at, now):
    """(ограничение, во сколько раз понижена оценка) для одного события; None — трек уже равен новым.

    banned — не предлагается, early — только если больше нечего, lowered — предлагается с пониженной оценкой.
    """
    if kind == "held":
        return "banned", 1
    if not at:
        return "lowered", RETURN_WEIGHT  # Когда слушали, неизвестно, но трек уже знаком.
    days, wait_days = max(0, now - at) / 86400, RETURN_DAYS[kind]
    if days >= FREE_DAYS:
        return None
    weight = RETURN_WEIGHT + (1 - RETURN_WEIGHT) * max(0, days - wait_days) / (FREE_DAYS - wait_days)
    if days < 1 and kind != "shown":
        return "banned", weight
    return ("early" if days < wait_days else "lowered"), weight


def remember(history, playlist_id=None):
    """Memory о прослушанном, скачанном и показанном. Любой трек когда-нибудь возвращается: сначала с пониженной оценкой."""
    now, banned, early, weights, familiar = time.time(), set(), {}, {}, set()
    events = [(track_key(artist, title), kind, at) for artist, title, kind, at in _events(history, playlist_id)]
    for key, kind, at in events + [(row["key"], "shown", row["shown"]) for row in _shown()]:
        if kind == "heard":
            familiar.add(key)
        if not (limits := _limits(kind, at, now)):
            continue
        limit, weight = limits
        if limit == "banned":
            banned.add(key)
        elif limit == "early":
            early[key] = max(at, early.get(key, 0))
        if kind != "held":
            weights[key] = min(weights.get(key, 1), weight)
    return Memory(banned, early, weights, familiar)


# Почему трек придержан, в порядке показа.
REASONS = {"held": "В «Моей волне» или в очереди", "shown": "Показан в подборе", "missing": "Не найден или не скачался",
           "unheard": "Скачан, но не прослушан", "heard": "Прослушан", "skipped": "Пролистан"}
EXCLUSIONS_PAGE = 200


def read_history():
    """(прослушивания, сколько из них из файла, почему не прочитан Navidrome).

    Читаются при любой доле: по ним волна узнаёт знакомые песни.
    """
    with connect() as db:
        # Файл истории загружает владелец сервиса, и к другим он не относится.
        imported = [] if person.get() else [tuple(row) for row in db.execute("SELECT artist,title,plays,last_played,'файл истории' FROM wave_history ORDER BY plays DESC")]
    try:
        return navidrome_history() + imported, len(imported), None
    except Exception as exc:
        log.warning("Could not read Navidrome history: %s", exc)
        return imported, len(imported), str(exc)


def exclusions(reason="", query="", offset=0):
    """Что сейчас придержано и почему: группы с числом треков и страница списка.

    У трека бывает несколько причин; показывается самая строгая.
    """
    now, strict, found = time.time(), ("banned", "early", "lowered"), {}
    history, _, problem = read_history()
    events = [(track_key(artist, title), artist, title, kind, at) for artist, title, kind, at in _events(history)]
    names = {key: (artist, title) for key, artist, title, _, _ in events}
    for row in _shown():
        # До версии 0.0.30 показанное хранилось без названий.
        artist, title = (row["artist"], row["title"]) if row["artist"] else names.get(row["key"], row["key"].split("\0"))
        events.append((row["key"], artist, title, "shown", row["shown"]))
    for key, artist, title, kind, at in events:
        if not (limits := _limits(kind, at, now)):
            continue
        limit, weight = limits
        back = at + (RETURN_DAYS[kind] * 86400) if at and limit != "lowered" else None
        # Строже то, что дольше не пускает трек; среди пониженных — у чего ниже оценка.
        order = (strict.index(limit), kind != "held", -(back or 0), weight)
        if key not in found or order < found[key][0]:
            found[key] = order, {"artist": artist, "title": title, "reason": kind, "limit": limit,
                                 "percent": 0 if limit == "banned" else round(weight * 100),
                                 "back": back, "free": at + FREE_DAYS * 86400 if at else None}
    items = [item for _, item in sorted(found.values(), key=lambda pair: pair[0])]
    counts = {kind: sum(item["reason"] == kind for item in items) for kind in REASONS}
    needle = query.strip().casefold()
    chosen = [item for item in items if (not reason or item["reason"] == reason)
              and needle in f"{item['artist']} — {item['title']}".casefold()]
    return {"groups": [{"id": kind, "title": title, "count": counts[kind], "days": RETURN_DAYS.get(kind)} for kind, title in REASONS.items()],
            "every": len(items), "total": len(chosen), "items": chosen[offset:offset + EXCLUSIONS_PAGE], "problem": problem,
            "rules": {"free_days": FREE_DAYS, "lowest": round(RETURN_WEIGHT * 100), "familiar": prefs.number("familiar")}}


def forget():
    """Снова разрешить показанное и уже имеющееся. Очередь, плейлисты и файлы не меняются."""
    with connect() as db:
        shown = db.execute("DELETE FROM wave_shown WHERE person=?", (person.get(),)).rowcount
    memory = remember([])
    save_settings({"wave_forgotten_at": time.time()})
    return {"shown": shown, "owned": len(memory.banned | memory.weights.keys())}


def candidates(results, level, job, keys=(), taken=()):
    """Предложения источников с учётом того, что волна помнит о треках; keys и taken пропускаются."""
    merged = {key: item for key, item in rank(results, level, job.exact).items() if key not in keys and key not in taken}
    for key, item in merged.items():
        item["score"] *= job.memory.weights.get(key, 1) * job.artist_weights.get(norm(item["artist"]), 1)
        item["familiar"] = key in job.memory.familiar
    return merged


def select(merged, shown, limit, before=(), cap=None, lift=True):
    """Набрать список по кругу между отправными точками, не больше PER_ARTIST песен исполнителя.

    before — уже выбранные треки: их исполнители тоже считаются, а их отправные точки уступают очередь новым.
    cap — сколько уже прослушанных может быть в списке; lift разрешает больше, если остальных не хватило.
    """
    chosen, per_artist, used = [], {}, {}
    familiar = sum(bool(item.get("familiar")) for item in before)
    for item in before:
        artist, seed = norm(item["artist"]), item["seeds"][0]
        per_artist[artist] = per_artist.get(artist, 0) + 1
        used[seed] = used.get(seed, 0) + 1

    def fill(pairs, cap=None):
        nonlocal familiar
        lanes = {}
        for key, item in sorted(pairs, key=lambda pair: -pair[1]["score"]):
            lanes.setdefault(item["seeds"][0], []).append((key, item))
        while lanes and len(chosen) < limit:
            least = min(used.get(seed, 0) for seed in lanes)
            for seed in [seed for seed in lanes if used.get(seed, 0) == least]:
                while lanes[seed]:
                    key, item = lanes[seed].pop(0)
                    artist, known = norm(item["artist"]), bool(item.get("familiar"))
                    if per_artist.get(artist, 0) < PER_ARTIST and not (known and cap is not None and familiar >= cap):
                        familiar += known
                        per_artist[artist] = per_artist.get(artist, 0) + 1
                        used[seed] = used.get(seed, 0) + 1
                        chosen.append((key, item))
                        break
                if not lanes[seed]:
                    del lanes[seed]
                if len(chosen) >= limit:
                    return

    fresh = [pair for pair in merged.items() if pair[0] not in shown]
    fill(fresh, cap)
    if cap is not None and lift:
        taken = {key for key, _ in chosen}
        fill([pair for pair in fresh if pair[0] not in taken])
    # Свежего не хватило: добираем то, чему ещё рано возвращаться, начиная с самого давнего.
    for key, item in sorted(((key, item) for key, item in merged.items() if key in shown), key=lambda pair: shown[pair[0]]):
        if len(chosen) < limit:
            fill([(key, item)])
    return chosen


def described(item):
    """Трек в том виде, в каком его получают интерфейс и плейлист."""
    about = {"artist": item["artist"], "title": item["title"], "match": None, "url": item["url"]}
    if item.get("library_path"):
        return {**about, "source": "Из библиотеки, ещё не прослушано", "navidrome_id": item["navidrome_id"], "library_path": item["library_path"]}
    artist, title = item["seeds"][0]
    reason = "Песня исполнителя" if item.get("own") else f"Похоже на {label((artist, title))}" if artist else f"По тегу «{title}»"
    return {**about, "source": f"{reason} · {', '.join(NAMES[name] for name in item['sources'])}"}


def remember_shown(chosen):
    now = time.time()
    with connect() as db:
        db.execute("DELETE FROM wave_shown WHERE shown<?", (now - FREE_DAYS * 86400,))
        db.executemany("""INSERT INTO wave_shown(key,shown,artist,title,person) VALUES(?,?,?,?,?)
            ON CONFLICT(person,key) DO UPDATE SET shown=excluded.shown,artist=excluded.artist,title=excluded.title""",
                       [(key, now, item["artist"], item["title"], person.get()) for key, item in chosen])


def ask_all(seeds, source, shares, job, pools, limit):
    """Спросить обо всех отправных точках. Вернуть {задача: (отправная точка, источник)}; ответ — {источник: треки}.

    Для «Всех источников» спрашиваются сразу все с ненулевой долей. У каждого свои потоки, поэтому медленный не задерживает остальных.
    """
    tasks = {}
    if job.exact and source in ("auto", "all"):
        # Один трек должны успеть посоветовать разные источники, поэтому спрашиваются все, а доли решают только, кого не спрашивать.
        names = [name for name in NAMES if source == "auto" or shares[name]]
        for name in names:
            pools.setdefault(name, ThreadPoolExecutor(WORKERS))
            for seed in seeds[:EXACT_SEEDS.get(name, SEEDS)]:
                tasks[pools[name].submit(collect, seed, name, job, pools["inner"])] = (seed, "auto")
        return tasks
    for name, quota in split(limit, shares).items() if source == "all" else [(source, limit)]:
        if source == "all" and not shares[name]:
            continue
        if name not in pools:
            pools[name] = ThreadPoolExecutor(WORKERS)
        # Чем больше треков нужно от медленного источника, тем больше точек он получает.
        mine = seeds[:max(RESERVE_SEEDS[name], 2 * quota)] if source == "all" and name in RESERVE_SEEDS else seeds
        for seed in mine:
            tasks[pools[name].submit(collect, seed, name, job, pools["inner"])] = (seed, name)
    return tasks


def gather(tasks, keys, shown, shares, level, limit, send, job, before=(), quick=0):
    """Единственный отбор для всех волн и источников. Вернуть (выбранное, число вариантов, были ли опоздавшие).

    Первые quick треков уходят в send из первых же ответов. Остальные выбираются, когда ответили все: тогда видно,
    что советуют сразу несколько источников, и список опирается на большее число отправных точек.
    shares — доли источников; недобор одного делят остальные по своим долям. Один источник и «Авто» — это одна доля
    на всё. before — уже выбранное раньше, входит в limit. Без send список только собирается. Если send вернул False,
    подбор прекращается.
    """
    shares = {source: share for source, share in shares.items() if share}
    waiting = {source: sum(name == source for _, name in tasks.values()) for source in shares}
    given, dry = dict.fromkeys(shares, 0), set()
    results, chosen, late = [], list(before), False

    def belongs(item, source):
        return source == "auto" or source in item["sources"]

    def quotas():
        """Сколько треков взять от каждого источника с учётом тех, кому больше нечего предложить."""
        left = limit - len(before) - sum(given[source] for source in dry)
        return {**given, **split(left, {source: share for source, share in shares.items() if source not in dry})}

    def fresh():
        taken = {key for key, _ in chosen}
        return candidates(results, level, job, keys, taken)

    def ready():
        return {key: item for key, item in fresh().items() if key not in shown}

    def give(pairs):
        chosen.extend(pairs)
        return not pairs or not send or send([item for _, item in pairs])

    def settle():
        """Добрать доли источников, чередуя источники, а внутри каждого — отправные точки."""
        found, added, used, per_artist = ready(), [], {}, {}

        def count(item):
            for counts, name in ((used, item["seeds"][0]), (per_artist, norm(item["artist"]))):
                counts[name] = counts.get(name, 0) + 1
        for _, item in chosen:
            count(item)
        familiar = sum(bool(item.get("familiar")) for _, item in chosen)
        while len(chosen) + len(added) < limit:
            wanted = quotas()
            short = [source for source in shares if source not in dry and given[source] < wanted[source]]
            if not short:
                break
            source = min(short, key=lambda name: given[name] / shares[name])
            key = min((key for key, item in found.items()
                       if belongs(item, source) and per_artist.get(norm(item["artist"]), 0) < PER_ARTIST
                       and not (item["familiar"] and familiar >= job.familiar_limit)),
                      key=lambda key: (used.get(found[key]["seeds"][0], 0), -found[key]["score"]), default=None)
            if key is None:
                dry.add(source)
                continue
            pair = key, found.pop(key)
            count(pair[1])
            familiar += pair[1]["familiar"]
            given[source] += 1
            added.append(pair)
        return added

    until, pending = time.monotonic() + DEADLINE, set(tasks)
    while pending:
        done, pending = wait(pending, timeout=max(0, until - time.monotonic()), return_when=FIRST_COMPLETED)
        if not done:
            late = True
            break
        for task in done:
            seed, source = tasks[task]
            waiting[source] -= 1
            results.append((seed, task.result()))
            job.consider(results[-1][1])
            need = min(quotas()[source] - given[source], len(before) + quick - len(chosen), limit - len(chosen))
            if not send or need <= 0:
                continue
            # Равная доля от каждой точки, о которой источник ещё не ответил: так список разнообразнее.
            share = min(need, -(-need // (waiting[source] + 1)))
            pairs = select({key: item for key, item in ready().items() if belongs(item, source) and seed in item["seeds"]},
                           {}, share, [item for _, item in chosen], job.familiar_limit, False)
            given[source] += len(pairs)
            if not give(pairs):
                return chosen, len(chosen) + len(fresh()), late
    if give(settle()) and len(chosen) < limit:
        # Свежего не хватило: добираем показанное раньше.
        pairs = select(fresh(), shown, limit - len(chosen), [item for _, item in chosen], job.familiar_limit, job.lift)
        for _, item in pairs:
            source = next(source for source in shares if belongs(item, source))
            given[source] += 1
        give(pairs)
    if len(shares) > 1:
        job.note("Взято из источников: " + ", ".join(f"{NAMES[source]} — {count}" for source, count in given.items()))
    return chosen, len(chosen) + len(fresh()), late


def checked(limit, level, source, shares=None, kind=None):
    if level not in LEVELS:
        raise ValueError("Неизвестная настройка известности.")
    if source not in ("auto", "all") and source not in NAMES:
        raise ValueError("Неизвестный источник.")
    if source == "all":
        shares = source_shares(kind) if shares is None else checked_shares(shares)
    return max(1, min(50, int(limit))), level, source, shares


# Идущие подборы с поиском: {плейлист: {"key": номер, "about": о чём}}. «Моя волна» и волна по запросу друг друга не ждут.
running, running_lock, store_lock = {}, threading.Lock(), threading.Lock()


def current_run(playlist_id=None):
    """Номер подбора с поиском, который идёт сейчас, или None. Без playlist_id — для «Моей волны»."""
    playlist_id = playlist_id or playlists.own_id(PLAYLIST_ID)
    drop_stuck(playlist_id)
    with running_lock:
        return running.get(playlist_id, {}).get("key")


def drop_stuck(playlist_id):
    """Забыть зависший подбор. Опомнившись, он увидит, что его заменили, и ничего не добавит."""
    with running_lock:
        stuck = running.get(playlist_id)
        if not stuck or time.monotonic() - stuck.get("at", time.monotonic()) < RUN_SECONDS:
            return
        del running[playlist_id]
    log_event("auto", f"Подбор шёл дольше {RUN_SECONDS // 60} минут и остановлен")
    try:
        portions.finish(stuck["key"], "Подбор завис и остановлен")
    except sqlite3.Error as exc:
        log.warning("Could not close stuck portion: %s", exc)


def any_run():
    """То же для любой волны; запрошенная пользователем важнее, а из них — начатая последней."""
    with running_lock:
        found = [playlist_id for playlist_id in running if is_request(playlist_id) and split_playlist(playlist_id)[1] == person.get()]
    return next(filter(None, map(current_run, reversed(found))), None) or current_run()


def abandon(playlist_ids):
    """Прекратить подборы для этих плейлистов: после этого они уже ничего не добавят."""
    with store_lock, running_lock:
        for playlist_id in playlist_ids:
            running.pop(playlist_id, None)


def start(limit=25, level="known", source="auto", download=True, job_id=None, shares=None, about=None, recent=None,
          quick=QUICK, fresh=False):
    """Подбирать в фоне и сразу отправлять найденное в очередь. Вернуть (номер, новый ли это подбор).

    Повторная команда во время подбора не запускает второй: плеер может прислать её несколько раз.
    У каждой волны по запросу свой плейлист, и подбираются они независимо.
    recent — это продолжение волны job_id о about, а в нём прослушанные из неё треки. Ни одну волну оно не заменяет,
    а новый заказ прекращает его, даже если он о том же.
    fresh — начать «Мою волну» заново: прежние треки уходят из плейлиста, когда готовы первые новые.
    Волна по запросу начинается заново с каждым заказом.
    quick — сколько первых треков взять из первых ответов; 0 — музыка ещё играет, и можно дождаться всех.
    """
    about = checked_about(about)
    options = checked(limit, level, source, shares, kind_of(about).id)
    key = job_id or uuid.uuid4().hex
    for playlist_id in list(running):
        drop_stuck(playlist_id)
    with running_lock:
        playlist_id = place_for(about) if about else playlists.own_id(PLAYLIST_ID)
        before = running.get(playlist_id)
        if before and (recent is not None or before["about"] == about and not before["refill"] and before.get("fresh", False) >= fresh):
            return before["key"], False
        running[playlist_id] = {"key": key, "about": about, "refill": recent is not None, "fresh": fresh, "at": time.monotonic()}
        running[playlist_id] = running.pop(playlist_id)   # Начатый последним стоит последним.
    try:
        with state.lock:
            epoch = state.stop_epoch
        if recent is None:
            portions.begin(key)
        else:
            portions.reopen(key)
        # Вместе с контекстом подбор узнаёт, для кого он.
        threading.Thread(target=contextvars.copy_context().run, args=(run, key, start_job(key, about, playlist_id), options, download, epoch, about, recent, quick, fresh), daemon=True).start()
    except Exception:
        finish_run(playlist_id, key)
        raise
    return key, True


def finish_run(playlist_id, key):
    with running_lock:
        if running.get(playlist_id, {}).get("key") == key:
            del running[playlist_id]


def run(key, job, options, download, epoch, about=None, recent=None, quick=QUICK, fresh=False):
    batch, playlist_id = (str(uuid.uuid4()), time.time()), job.playlist_id
    title = name_of(playlist_id)

    def send(items):
        # Проверка и запись вместе: иначе прежняя волна могла бы дописать треки в уже начатую новую.
        with store_lock:
            with state.lock:
                stopped = state.stop_epoch != epoch
            # Выбранное вручную тоже начинает волну заново, но подбором не числится.
            saved = waves.get(playlist_id)
            replaced = current_run(playlist_id) != key or recent is not None and not (saved and saved.run == key)
            if stopped or replaced:
                job.note("Поиск остановлен, подбор прекращён" if stopped else "Начата другая волна, этот подбор прекращён")
                return False
            items = [described(item) for item in items]
            if about:
                playlists.start_request(playlist_id, key, batch[1], about)
            elif fresh:
                playlists.start_over(key, batch[1])
            name = playlists.unique_playlist_name(title, playlist_id)
            # Плейлист хранит весь текущий список, поэтому каждый раз записывается вместе с уже переданным.
            stored = playlists.store_recommendation_playlist([*job.items, *items], playlist_id, name, "wave")
            playlists.order_again(stored[-len(items):])
            library.attach(stored[-len(items):])
            if about:
                playlists.take_saved(playlist_id, stored[-len(items):])
            playlists.queue_recommendations(stored[-len(items):], download=download, batch=batch)
            portions.add(key, stored[-len(items):])
        with job.lock:
            job.items.extend(items)
        for what, chosen in (("Отправлено на поиск", [item for item in items if not item.get("library_path")]),
                             ("Взято из библиотеки", [item for item in items if item.get("library_path")])):
            if chosen:
                job.note(f"{what}: {', '.join(label((item['artist'], item['title'])) for item in chosen)}")
        library.release(playlist_id)
        job.flush()
        return True

    try:
        result = recommend(*options, job=job, send=send, about=about, recent=recent, quick=quick)
        if all(item.get("library_path") for item in result.pop("items")) and (reasons := {row["error"] for row in job.sources() if row["error"]}) and not job.offers_found():
            job.error = "Источники не ответили: " + "; ".join(sorted(reasons))
        job.result = result
    except ValueError as exc:
        job.error = str(exc)
    except Exception:
        log.exception("Wave run failed")
        job.error = "Не удалось подобрать треки. Подробности — в журнале приложения."
        job.note(job.error)
    finally:
        job.flush()
        try:
            portions.finish(key, job.error)
        except sqlite3.Error as exc:
            log.warning("Could not save wave portion: %s", exc)
        finish_run(playlist_id, key)
        job.done = True


def songs_of(artist, source, shares, job):
    """(кто ответил, песни исполнителя, популярные первыми)."""
    order = [source] if source in ("yandex", "deezer") else [
        name for name in ("yandex", "deezer") if source == "auto" or source == "all" and shares[name]] or ["deezer"]
    for name in order:
        songs = job.ask(name, artist, "", lambda name=name: wave_sources.own_songs(name, artist))
        if songs:
            job.consider({name: songs})
            return name, songs
    return None, []


def part(count, percent):
    """Столько треков из count — это percent процентов; при ненулевой доле хотя бы один."""
    return max(1, int(count * percent / 100 + .5)) if percent else 0


def own_part(artist, source, shares, level, limit, keys, shown, job):
    """(песни самого исполнителя для начала волны, отправные точки из его популярных песен)."""
    whole = Seed(artist, "", "выбранный исполнитель")
    job.named([whole])
    name, songs = songs_of(artist, source, shares, job)
    if not songs:
        return [], [whole]
    found = {key: {**item, "own": True} for key, item in candidates([((artist, ""), {name: songs})], level, job, keys).items()}
    best = sorted(found.items(), key=lambda pair: (shown.get(pair[0], 0), -pair[1]["score"]))
    popular = songs[:10]
    return best[:part(limit, prefs.own_share())], [
        Seed(artist, item["title"], "популярная песня выбранного исполнителя") for item in random.sample(popular, min(5, len(popular)))]


def unheard_songs(ask, seeds, known):
    """По одной незнакомой песне любимых исполнителей, до четверти списка."""
    count = part(ask.goal, EXACT_OWN)
    names = list({norm(artist): artist for artist, _ in seeds}.values())[:count + 2]   # Двое про запас: у кого-то знакомо всё.
    ask.job.named([Seed(artist, "", "исполнитель любимой песни") for artist in names])
    pool = ThreadPoolExecutor(len(names))
    tasks = {pool.submit(songs_of, artist, ask.source, ask.shares, ask.job): artist for artist in names}
    wait(tasks, timeout=RESERVE_WAIT)
    pool.shutdown(wait=False, cancel_futures=True)
    memory, picked = ask.job.memory, []
    skip = memory.banned | memory.early.keys() | memory.familiar | known
    for task, artist in tasks.items():
        if not task.done() or task.cancelled():
            continue
        name, songs = task.result()
        found = candidates([((artist, ""), {name: songs})], ask.level, ask.job, skip) if songs else {}
        popular = [key for item in songs if (key := track_key(item["artist"], item["title"])) in found][:5]
        if popular:
            key = random.choice(popular)
            picked.append((key, {**found[key], "own": True}))
    return picked[:count]


def neighbours(job, chosen, artist):
    """Лучшие находки разных исполнителей: от них волна расходится дальше. Уже знакомые треки тоже годятся."""
    with job.lock:
        offers = [(seed, {source: found}) for seed, source, found in job.offers]
    others = sorted(rank(offers, "mixed").items(), key=lambda pair: -pair[1]["score"])
    picked, used = [], {norm(artist)}
    for item in [item for _, item in chosen] + [item for _, item in others]:
        if len(picked) < NEAR and norm(item["artist"]) not in used:
            used.add(norm(item["artist"]))
            picked.append(Seed(item["artist"], item["title"], "находка этой волны"))
    return picked


class Weave:
    """Вставляет песни самого исполнителя или библиотеки между похожими так, чтобы их доля с начала списка была percent: при 25 — первой и через каждые три."""

    def __init__(self, own, send, percent):
        self.own, self.send, self.percent, self.stopped = list(own), send, percent, False
        self.placed, self.count = 0, 0

    def mixed(self, items):
        result = []
        for item in items:
            while self.own and self.placed * 100 < self.percent * (self.count + 1):
                result.append(self.own.pop(0)[1])
                self.placed += 1
                self.count += 1
            result.append(item)
            self.count += 1
        return result

    def __call__(self, items):
        self.stopped = not self.send(self.mixed(items))
        return not self.stopped

    def finish(self):
        """Отправить то, что не поместилось между похожими."""
        if self.own and not self.stopped and self.send([item for _, item in self.own]):
            self.own = []


class Kind(typing.NamedTuple):
    """Вид волны. Опрос источников, отбор, повторы, редкость и очередь у всех общие; здесь только то, чем виды отличаются.

    Чтобы добавить волну, достаточно строки в KINDS и функции start, которая скажет, от чего отталкиваться.
    """
    id: str
    title: str
    description: str     # для плеера
    note: str            # для веб-интерфейса
    section: str         # main — «Моя волна», now — включается сразу, choose — после выбора песни, исполнителя или тега, test — только в веб-интерфейсе
    start: typing.Callable[["Ask"], "Start"]
    asks: tuple = ()     # что нужно указать: artist, title, tag
    # Расходиться ли дальше, к похожему на находки: None — нет, 0 — только при недоборе, .5 — отдать этому половину списка.
    spread: float | None = None
    # Точный отбор: важнее всего, сколько раз трек посоветовали. Продолжение тоже подбирается только от любимого.
    exact: bool = False
    # Продолжение подбирается от исходного, а не от прослушанного в волне: иначе она ушла бы от темы.
    stays: bool = False


class Ask(typing.NamedTuple):
    """Что известно виду волны в начале подбора."""
    about: dict
    history: list
    source: str
    shares: dict
    level: str
    goal: int
    job: Job


class Start(typing.NamedTuple):
    """От чего отталкиваться: точки (исполнитель, название), ключи песен, которые не нужны, и песни для начала списка."""
    seeds: list
    known: set = frozenset()
    own: list = ()
    percent: int = 0     # какую долю списка занимают эти песни


def start_mine(ask):
    problem = None
    try:
        found, loved = favourites()
    except ValueError as exc:
        found, loved, problem = [], set(), str(exc)
        ask.job.note(problem)
    # Любимые песни — отдельная часть, иначе доля прослушиваний была бы неточной.
    plays = [row for row in ask.history if track_key(row[0], row[1]) not in loved]
    share = history_share()
    ask.job.note(f"Отправные точки: прослушивания — {share}%, избранное — {100 - share}%")
    seeds, percent, own = choose_seeds(plays, found, share), prefs.number("unheard"), []
    try:
        own = library.unheard(part(ask.goal, percent), ask.job.memory)
    except RuntimeError as exc:
        ask.job.note(f"Непрослушанные песни библиотеки взять не удалось: {exc}")
    else:
        if own:
            ask.job.note("Из библиотеки, ещё не прослушано: " + ", ".join(label((item["artist"], item["title"])) for _, item in own))
        elif percent and navidrome.configured():
            ask.job.note("Непрослушанных песен, которые можно добавить, в библиотеке нет")
    if seeds or len(own) >= ask.goal:
        return Start(seeds, own=own, percent=percent)
    raise ValueError(problem or "Отметьте любимые песни или послушайте что-нибудь" + ("." if navidrome.configured() else
                     ": сервис узнаёт об этом из Navidrome, подключите его в «Настройках»."))


def start_artists(ask):
    names = artists()
    if not names:
        raise ValueError("Добавьте исполнителей в список «Исполнители и история».")
    return Start([Seed(name, "", "исполнитель из списка") for name in random.sample(names, min(SEEDS, len(names)))])


def start_starred(ask):
    return Start(*starred_seeds())


def start_precise(ask):
    loved = loved_songs(ask.history)
    seeds, known = by_turns(list(loved.values())), set(loved)
    ask.job.artist_weights = disliked_artists()
    ask.job.begin("Ищу незнакомые песни любимых исполнителей")
    return Start(seeds, known, unheard_songs(ask, seeds, known), EXACT_OWN)


def start_track(ask):
    seed = Seed(ask.about["artist"], ask.about["title"], "выбранный трек")
    return Start([seed], {track_key(*seed)})


def start_artist(ask):
    ask.job.begin("Ищу песни исполнителя")
    own, seeds = own_part(ask.about["artist"], ask.source, ask.shares, ask.level, ask.goal, ask.job.memory.banned, ask.job.memory.early, ask.job)
    return Start(seeds, own=own, percent=prefs.own_share())


def start_tag(ask):
    able = [name for name in wave_sources.TAGGED if ask.source in ("auto", name) or ask.source == "all" and ask.shares[name]]
    if not able:
        raise ValueError("Выбранный источник не ищет песни по тегу. Это умеют " + ", ".join(NAMES[name] for name in wave_sources.TAGGED) + ".")
    return Start([Seed("", ask.about["tag"], "выбранный тег")])


# Все волны в том порядке, в каком их показывают плеер и веб-интерфейс.
KINDS = {kind.id: kind for kind in (
    Kind("wave", PLAYLIST_NAME, "Новые треки по вашим прослушиваниям и избранному", "", "main", start_mine),
    Kind("starred", "Похожее на избранное", "Новые треки, похожие на любимые песни, альбомы и исполнителей",
         "Отправные точки — любимые песни, альбомы и исполнители из Navidrome.", "now", start_starred),
    Kind("precise", "Точно в моём вкусе", "Самое похожее на любимые песни и те, что вы слушаете чаще всего",
         f"Отправные точки — любимые песни из Navidrome и прослушанные больше {LOVED_PLAYS} раз. Чаще берётся то, что советуют "
         "несколько источников или по нескольким песням.", "now", start_precise, exact=True),
    Kind("track", "По треку", "Новые треки, похожие на выбранную песню",
         "Половина списка — самое похожее на этот трек, остальное — похожее на лучшие находки.", "choose", start_track,
         asks=("artist", "title"), spread=.5),
    Kind("artist", "По исполнителю", "Песни исполнителя и новые треки, похожие на его музыку",
         "Часть песен — самого исполнителя (по умолчанию каждая четвёртая), остальные — похожие.", "choose", start_artist,
         asks=("artist",), spread=0),
    Kind("tag", "По тегу", "Новые треки по жанру, настроению или занятию",
         "Песни берутся из открытых плейлистов, в названии которых есть этот тег: жанр, настроение, занятие, время.", "choose", start_tag,
         asks=("tag",), spread=0, stays=True),
    Kind("artists", "По списку исполнителей (проба)", "Новые треки, похожие на исполнителей из списка",
         "Отправные точки — исполнители из списка «Исполнители и история». В плеере этой волны нет.", "test", start_artists),
)}


def recommend(limit=25, level="known", source="auto", shares=None, job_id=None, job=None, send=None, about=None, recent=None,
              quick=0):
    """Подобрать треки. Без send ничего не ищет в Soulseek и не ставит в очередь. about — волна по треку, исполнителю, тегу или избранному.

    recent — прослушанные треки этой волны: вторая половина списка подбирается похожей на случайные из них.
    """
    about = checked_about(about)
    kind = kind_of(about)
    limit, level, source, shares = checked(limit, level, source, shares, kind.id)
    job, notes = job or start_job(job_id, about), []
    job.exact = kind.exact
    recent = [Seed(*seed, "прослушано в этой волне") for seed in random.sample(recent, min(RECENT_SEEDS, len(recent)))
              ] if recent and not (kind.exact or kind.stays) else []
    goal = (limit + 1) // 2 if recent else limit   # столько подбирается от исходного трека
    job.begin("Читаю историю прослушиваний")
    history, imported, problem = read_history()
    if problem:
        notes.append(f"Историю Navidrome прочитать не удалось: {problem}")
        job.note(notes[-1])
    else:
        job.note(f"Песен в истории: Navidrome — {len(history) - imported}, из файла — {imported}")
    if source in NAMES:
        with down_lock:
            down.pop(source, None)
    if about:
        job.note(about_text(about))
    job.memory, job.familiar_limit = remember(history, job.playlist_id), part(limit, prefs.number("familiar"))
    if not job.familiar_limit:
        job.memory.banned.update(job.memory.familiar)
    keys, shown = job.memory.banned, job.memory.early
    try:
        seeds, known, own, percent = kind.start(Ask(about, history, source, shares, level, goal, job))
    except ValueError as exc:
        job.note(str(exc))
        raise
    keys |= known
    if seeds:
        job.note("Отталкиваюсь от: " + job.named(seeds))
    job.begin("Ищу песни по тегу" if kind.id == "tag" else "Спрашиваю источники о похожем")
    pools = {"inner": ThreadPoolExecutor(24)}
    weave = Weave(own, send, percent)
    push, tasks, total, late = weave if send else None, {}, 0, False
    if source == "all" and not kind.exact:
        job.note("Доли источников: " + ", ".join(f"{NAMES[name]} — {part}%" for name, part in shares.items()))

    pooled = "auto" if kind.exact and source == "all" else source

    def ask_about(seeds, count, keys, shown, before=()):
        """Спросить о похожем на seeds и дополнить before до count треков."""
        nonlocal total, late
        if len(before) >= count:
            return list(before)
        now = max(0, quick - (len(before) - len(own)))
        asked = ask_all(seeds, source, shares, job, pools, count - len(before))
        tasks.update(asked)
        chosen, total, slow = gather(asked, keys, shown, shares if source == "all" and not kind.exact else {pooled: 100}, level, count, push, job, before, now)
        late = late or slow
        return chosen

    try:
        if kind.spread is not None:
            # Сначала самое близкое, без повторов показанного; затем похожее на лучшие находки, которому отводится доля spread.
            # При пополнении прослушанные треки уже дают разнообразие, и от исходного берётся только близкое.
            near = min(goal, limit - int(limit * kind.spread))
            job.lift = False
            chosen = ask_about(seeds, near, keys | set(shown), {}, own) if len(own) < near else own
            job.lift = True
            if len(chosen) < goal and not weave.stopped:
                further = neighbours(job, chosen[len(own):], about["artist"])
                if further:
                    job.note("Иду дальше от находок: " + job.named(further))
                seeds = seeds + further
                chosen = ask_about(seeds, goal, keys, shown, chosen)
        else:
            chosen = ask_about(seeds, goal, keys, shown, own)
        if recent and not weave.stopped:
            job.note("Вторая половина — похожее на прослушанное в этой волне: " + job.named(recent))
            seeds = seeds + recent
            chosen = ask_about(recent, limit, keys, shown, chosen)
        if late:
            notes.append("Часть источников отвечала слишком долго, список собран без них.")
        if send:
            weave.finish()
            unsent = {key for key, _ in weave.own}
            chosen = [pair for pair in chosen if pair[0] not in unsent]
    finally:
        for pool in pools.values():
            pool.shutdown(wait=False, cancel_futures=True)
    if about and not chosen and not any(found for _, _, found in job.offers):
        reasons = "; ".join(sorted({row["error"] for row in job.sources() if row["error"]}))
        nothing = "По этому тегу ничего не нашлось" if kind.id == "tag" else "Источники не нашли ничего похожего"
        job.note(f"{nothing}. {f'Причина: {reasons}' if reasons else 'Проверьте написание или выберите другой источник.'}")
        raise ValueError(job.log[-1]["text"])
    job.begin("Собираю список")
    job.note(f"Вариантов {total}, выбрано {len(chosen)}")
    remember_shown(chosen)
    job.chosen = {key for key, _ in chosen}
    for task in tasks:
        # Ответы, пришедшие после конца подбора, тоже остаются в постоянном логе.
        task.add_done_callback(lambda _: job.flush())
    offered = job.variants()
    counts = {reason: sum(row["reason"] == reason for row in offered) for reason in OUTCOMES.values()}
    job.detail(f"Всего предложено разных треков {len(offered)}. " + "; ".join(f"{reason} — {count}" for reason, count in counts.items() if count))
    job.flush()
    items = [described(item) for item in (weave.mixed([item for _, item in chosen[len(own):]]) + [item for _, item in weave.own] if own and not send
                                          else [item for _, item in chosen])]
    report = job.snapshot()
    return {"items": items, "sources": report["sources"], "notes": notes, "seconds": report["seconds"], "log": report["log"],
            "seeds": [label(seed) for seed in seeds], "variants": len(offered)}
