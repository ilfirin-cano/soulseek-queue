"""«Волна»: подбор похожих треков по прослушиваниям и любимым исполнителям."""
import csv
import io
import json
import logging
import random
import re
import sqlite3
import threading
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, TimeoutError as LateAnswers, as_completed, wait

from . import navidrome, playlists, portions, state, wave_sources
from .config import REQUEST_PLAYLIST_ID, WAVE_PLAYLIST_ID
from .db import connect, save_settings, settings
from .wave_sources import NAMES, SourceError, norm, track_key

log = logging.getLogger("soulqueue")
PLAYLIST_ID = WAVE_PLAYLIST_ID
PLAYLIST_NAME = "Моя волна"
REQUEST_NAME = "Волна по запросу"
KINDS = ("track", "artist", "starred")   # волна по треку, по исполнителю, по избранному
NEAR = 8            # от стольких лучших находок волна по запросу расходится дальше
RECENT_SEEDS = 5    # от стольких случайных прослушанных треков подбирается половина пополнения
OWN_SHARE = 4       # в волне по исполнителю каждая четвёртая песня его собственная
STARRED_ALBUMS = 10  # из стольких случайных любимых альбомов берётся по песне
RESERVES = ("deezer", "listenbrainz", "youtube")
LEVELS = ("known", "mixed", "rare")
SEEDS = 30
WORKERS = 10        # столько отправных точек опрашивается одновременно: первые ответы не ждут запросов обо всех остальных
# Запас спрашивается не обо всех точках: Deezer тратит на каждую до 10 запросов, а ListenBrainz просит не спешить.
RESERVE_SEEDS = {"deezer": 10, "listenbrainz": 10}
HISTORY_SONGS = 500   # столько самых частых и столько же недавних песен читается из Navidrome
ENOUGH = 8          # столько вариантов на одну отправную точку достаточно, чтобы не спрашивать запасные источники
PER_ARTIST = 2
DEADLINE = 40
RUN_SECONDS = 300     # подбор, который идёт дольше, считается зависшим и не мешает следующему
RESERVE_WAIT = 8      # ради скорости медленный запасной источник пропускается
MAX_FAILURES = 4      # столько сбоев подряд отключают источник на DOWN_SECONDS
SHOWN_DAYS = 30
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


navidrome_cache = {"at": 0.0, "songs": [], "error": None}


def forget_navidrome():
    navidrome_cache.update(at=0.0, songs=[], error=None)
    navidrome.session.clear()
    portions.lookup.update(next=0.0, error=None)
    state.navidrome_status = {"state": "wait", "error": None}
    state.navidrome_check_event.set()


def navidrome_history():
    """Самые частые, недавние и любимые песни Navidrome."""
    if not navidrome.configured():
        return []
    age = time.time() - navidrome_cache["at"]
    if navidrome_cache["error"] and age < 60:
        raise RuntimeError(navidrome_cache["error"])
    if not navidrome_cache["error"] and age < 600:
        return navidrome_cache["songs"]
    try:
        songs = _read_navidrome()
    except Exception as exc:
        navidrome_cache.update(at=time.time(), songs=[], error=str(exc))
        raise
    navidrome_cache.update(at=time.time(), songs=songs, error=None)
    return songs


def _read_navidrome():
    songs = {}

    def add(song, bonus=0):
        artist, title = song.get("artist"), song.get("title")
        if not artist or not title:
            return
        played = _date(str(song.get("playDate") or song.get("played") or "")[:19].replace("T", " "))
        songs[track_key(artist, title)] = (artist, title, int(song.get("playCount") or 0) + bonus, played)

    for song in navidrome.played_songs(HISTORY_SONGS):
        add(song)
    for song in navidrome.navidrome_call("getStarred2", wait_seconds=8).get("starred2", {}).get("song") or []:
        add(song, bonus=5)
    return list(songs.values())


# Подбор

def history_share():
    """Доля отправных точек из прослушиваний, в процентах."""
    return max(0, min(100, int(settings()["wave_history_share"])))


def choose_seeds(history, names, share=60, count=SEEDS):
    """Отправные точки: share процентов — частое, недавнее и случайное из истории, остальное — исполнители из списка.

    Если одной части не хватает, список дополняет другая. Порядок случайный: при немедленном поиске
    список может набраться раньше, чем ответят обо всех точках, и доля не должна от этого меняться.
    """
    chosen, used = [], set()

    def take(artist, title):
        if norm(artist) and norm(artist) not in used:
            used.add(norm(artist))
            chosen.append((artist, title))

    pools = []

    def take_history(wanted):
        while len(chosen) < wanted and any(pools):
            for rows in pools:
                if rows and len(chosen) < wanted:
                    take(*rows.pop()[:2])

    if history and share:
        best = sorted(history, key=lambda row: -row[2])[:100]
        recent = sorted(history, key=lambda row: -row[3])[:100]
        pools = [random.sample(rows, len(rows)) for rows in (best, recent, history[:5000])]
        take_history(max(1, round(count * share / 100)))
    for name in random.sample(names, len(names)):
        if len(chosen) >= count:
            break
        take(name, "")
    take_history(count)
    random.shuffle(chosen)
    return chosen


def split(total, weights):
    """Разделить total на целые части пропорционально весам, чтобы сумма сошлась точно."""
    whole = sum(weights.values())
    if not whole:
        return dict.fromkeys(weights, 0)
    parts = {name: total * weight // whole for name, weight in weights.items()}
    order = sorted(weights, key=lambda name: -(total * weights[name] % whole))
    for name in order[:total - sum(parts.values())]:
        parts[name] += 1
    return parts


def source_shares():
    """Доли источников для «Всех источников», в сумме 100 процентов."""
    return checked_shares(json.loads(settings()["wave_source_shares"]))


def checked_shares(shares):
    if not isinstance(shares, dict) or set(shares) - set(NAMES):
        raise ValueError("Доли источников заданы неверно.")
    shares = {name: int(shares.get(name) or 0) for name in NAMES}
    if any(not 0 <= share <= 100 for share in shares.values()) or not any(shares.values()):
        raise ValueError("Доля источника — от 0 до 100 процентов, и хотя бы одна должна быть больше нуля.")
    return split(100, shares)


def save_shares(shares):
    shares = checked_shares(shares)
    save_settings({"wave_source_shares": json.dumps(shares)})
    return shares


def checked_about(about):
    """О чём волна: None — обычная, иначе словарь kind, artist, title."""
    if about is None:
        return None
    if not isinstance(about, dict) or about.get("kind") not in KINDS:
        raise ValueError("Волна бывает по треку (track), исполнителю (artist) или избранному (starred).")
    kind = about["kind"]
    artist, title = (" ".join(str(about.get(name) or "").split())[:300] for name in ("artist", "title"))
    if kind != "starred" and not norm(artist):
        raise ValueError("Укажите исполнителя.")
    if kind == "track" and not norm(title):
        raise ValueError("Укажите название трека.")
    return {"kind": kind, "artist": artist if kind != "starred" else "", "title": title if kind == "track" else ""}


def about_text(about):
    return "избранному" if about["kind"] == "starred" else f"«{label((about['artist'], about['title']))}»"


def playlist_of(about):
    return (REQUEST_PLAYLIST_ID, REQUEST_NAME) if about else (PLAYLIST_ID, PLAYLIST_NAME)


def starred_seeds():
    """(отправные точки, ключи любимых песен): любимые песни, исполнители и по песне из любимых альбомов."""
    if not navidrome.configured():
        raise ValueError("Избранное хранится в Navidrome. Подключите его в «Настройках».")
    try:
        starred = navidrome.navidrome_call("getStarred2", wait_seconds=8).get("starred2") or {}
        albums = starred.get("album") or []
        songs = [(song.get("artist"), song.get("title")) for song in starred.get("song") or []]
        found = songs + [(artist.get("name"), "") for artist in starred.get("artist") or []]
        for album in random.sample(albums, min(STARRED_ALBUMS, len(albums))):
            tracks = (navidrome.navidrome_call("getAlbum", wait_seconds=8, id=album["id"]).get("album") or {}).get("song") or []
            if tracks:
                song = random.choice(tracks)
                found.append((song.get("artist"), song.get("title")))
    except RuntimeError as exc:
        raise ValueError(f"Избранное прочитать не удалось: {exc}") from exc
    lanes = {}
    for artist, title in random.sample(found, len(found)):
        if norm(artist):
            lanes.setdefault(norm(artist), {})[(artist, title or "")] = True
    if not lanes:
        raise ValueError("В избранном Navidrome пока ничего нет. Отметьте любимые песни, альбомы или исполнителей.")
    # По кругу: сначала все исполнители по одному разу, потом вторые песни тех же.
    lanes, seeds = [list(lane) for lane in lanes.values()], []
    while any(lanes) and len(seeds) < SEEDS:
        seeds += [lane.pop() for lane in lanes if lane]
    return seeds[:SEEDS], {track_key(artist, title) for artist, title in songs if artist and title}


def label(seed):
    return " — ".join(part for part in seed if part)


class Job:
    """Ход одного подбора: что делается сейчас, что уже сделано и что ответил каждый источник."""

    def __init__(self, about=None):
        self.playlist_id = playlist_of(about)[0]
        self.lock, self.started, self.stage = threading.Lock(), time.monotonic(), "Начинаю"
        self.log, self.active = [], {}
        # Строки подробного лога, ещё не записанные в базу.
        self.trace = []
        # Всё, что прислали источники, и сведения, по которым видно, почему трек не выбран.
        self.offers, self.considered, self.rejected = [], set(), set()
        self.excluded, self.shown, self.chosen = set(), {}, None
        # Для подбора с немедленным поиском: что уже передано в очередь и чем всё закончилось.
        self.items, self.done, self.error, self.result = [], False, None, None
        self.reserve_left = dict(RESERVE_SEEDS)
        self.rows = {name: {"name": title, "asked": 0, "answered": 0, "tracks": 0, "error": None} for name, title in NAMES.items()}

    def seconds(self):
        return round(time.monotonic() - self.started, 1)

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
            self.note(f"{reason} (запрос по «{label(seed)}»)")
        return []

    def ask(self, source, artist, title, load=None):
        """Спросить источник о похожем или, если передано load, выполнить другой запрос к нему."""
        seed = (artist, title)
        with down_lock:
            until, reason = down.get(source, (0, None))
        if until > time.time():
            return self.fail(source, seed, reason)
        started, key = time.monotonic(), (source, seed)
        prefix = f"{NAMES[source]} · {label(seed)}: "

        def show(text):
            with self.lock:
                self.active[key] = prefix + text
            self.detail(prefix + text)
        wave_sources.current.report = show
        show("отправляю запрос")
        with self.lock:
            self.rows[source]["asked"] += 1
        try:
            found = load() if load else wave_sources.similar(source, artist, title, random.choice)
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

        def outcome(key):
            if key in self.chosen:
                return "chosen"
            if key in self.excluded:
                return "owned"
            if key not in self.considered:
                return "late"
            if key in self.rejected:
                return "unverified"
            if key in self.shown:
                return "shown"
            return "artist" if per_artist.get(key.split("\0")[0], 0) >= PER_ARTIST else "spare"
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
    "shown": f"Уже предлагались за последние {SHOWN_DAYS} дней",
    "owned": "Уже прослушаны, скачаны или стоят в очереди",
    "unverified": "Не подтвердились в каталоге Deezer",
    "late": "Пришли, когда список был уже собран",
}
jobs, jobs_lock, latest = {}, threading.Lock(), None
LOG_PAGE = 500          # столько строк постоянного лога отдаётся за раз


def start_job(key, about=None):
    """Новый подбор. Подробный лог начинается заново, постоянный продолжается."""
    global latest
    clear_log()
    job = latest = Job(about)
    if key:
        with jobs_lock:
            jobs[key] = job
            while len(jobs) > 20:
                jobs.pop(next(iter(jobs)))
    return job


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
    try:
        with connect() as db:
            db.execute("INSERT INTO wave_log(at,status,text) VALUES(?,?,?)", (at or time.time(), status, text))
    except sqlite3.Error as exc:
        log.warning("Could not save wave log: %s", exc)


def full_log():
    """Подробный лог последнего подбора вместе с поиском и скачиванием его треков."""
    if latest:
        latest.flush()
    with connect() as db:
        return [dict(row) for row in db.execute("SELECT id,at,status,track,text FROM wave_log WHERE id>? ORDER BY at,id",
                                                (int(settings()["wave_log_from"]),))]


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


def rank(results, level):
    """Объединить ответы: выше треки, которые советуют несколько источников или отправных точек."""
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
                score = 1 / (1 + index / 10)
                place = places[source].get(item["popularity"], .5)
                if level != "mixed":
                    score *= .3 + 1.4 * (place if level == "known" else 1 - place)
                entry = merged.setdefault(track_key(item["artist"], item["title"]), {**item, "scores": [], "seeds": [], "sources": []})
                # Deezer на все песни исполнителя отвечает одинаково: это один совет, а не несколько.
                voice = (source, norm(seed[0]))
                if source != "deezer" or voice not in entry.setdefault("voices", set()):
                    entry["scores"].append(score)
                    entry.setdefault("voices", set()).add(voice)
                entry["check"] = entry.get("check", False) and item.get("check", False)
                if seed not in entry["seeds"]:
                    entry["seeds"].append(seed)
                if source not in entry["sources"]:
                    entry["sources"].append(source)
    for entry in merged.values():
        entry.pop("voices")
        scores = sorted(entry.pop("scores"), reverse=True)
        entry["score"] = (scores[0] + .3 * sum(scores[1:4])) * random.uniform(.8, 1.2)
    return merged


def excluded_keys(history):
    """Уже слушали, скачали или поставили в очередь."""
    keys, forgotten = {track_key(row[0], row[1]) for row in history}, float(settings()["wave_forgotten_at"])
    with connect() as db:
        # У записи плейлиста важно, когда добавлен сам трек, а не когда докачался файл.
        titles = [row[0] for row in db.execute("""SELECT title FROM tracks WHERE created>:at UNION
            SELECT e.title FROM playlist_entries e LEFT JOIN tracks t ON t.id=e.track_id
            WHERE COALESCE(t.created,e.created)>:at""", {"at": forgotten})]
        shown = {row["key"]: row["shown"] for row in db.execute("SELECT key,shown FROM wave_shown WHERE shown>?",
                                                              (time.time() - SHOWN_DAYS * 86400,))}
    for title in titles:
        parts = re.split(r"\s+[-–—]\s+", title, maxsplit=1)
        if len(parts) == 2:
            keys.add(track_key(*parts))
    return keys, shown


def forget():
    """Снова разрешить показанное и уже имеющееся. Очередь, плейлисты и файлы не меняются."""
    owned, shown = excluded_keys([])
    with connect() as db:
        db.execute("DELETE FROM wave_shown")
    save_settings({"wave_forgotten_at": time.time()})
    return {"shown": len(shown), "owned": len(owned)}


def select(merged, shown, limit, before=()):
    """Набрать список по кругу между отправными точками, не больше PER_ARTIST песен исполнителя.

    before — уже выбранные треки: их исполнители тоже считаются.
    """
    chosen, per_artist = [], {}
    for item in before:
        artist = norm(item["artist"])
        per_artist[artist] = per_artist.get(artist, 0) + 1

    def fill(candidates):
        lanes = {}
        for key, item in sorted(candidates, key=lambda pair: -pair[1]["score"]):
            lanes.setdefault(item["seeds"][0], []).append((key, item))
        while lanes and len(chosen) < limit:
            for seed in list(lanes):
                while lanes[seed]:
                    key, item = lanes[seed].pop(0)
                    artist = norm(item["artist"])
                    if per_artist.get(artist, 0) < PER_ARTIST:
                        per_artist[artist] = per_artist.get(artist, 0) + 1
                        chosen.append((key, item))
                        break
                if not lanes[seed]:
                    del lanes[seed]
                if len(chosen) >= limit:
                    return

    fill([pair for pair in merged.items() if pair[0] not in shown])
    # Свежего не хватило: добираем показанное раньше других.
    for key, item in sorted(((key, item) for key, item in merged.items() if key in shown), key=lambda pair: shown[pair[0]]):
        if len(chosen) < limit:
            fill([(key, item)])
    return chosen


def verified(merged, pool, job, most=80):
    """Проверить по каталогу лучшие треки, известные только YouTube: там много случайных роликов."""
    doubtful = sorted((pair for pair in merged.items() if pair[1].get("check")), key=lambda pair: -pair[1]["score"])[:most]
    if not doubtful:
        return merged

    tasks = {pool.submit(wave_sources.deezer_has, item["artist"], item["title"]): key for key, item in doubtful}
    done, _ = wait(tasks, timeout=RESERVE_WAIT)
    answered = [task for task in done if not task.exception()]
    if not answered:
        return merged  # Каталог недоступен: лучше непроверенный список, чем пустой.
    good = {tasks[task] for task in answered if task.result()}
    bad = {key: item for key, item in merged.items() if item.get("check") and key not in good}
    if bad:
        job.rejected.update(bad)
        job.detail("Не подтвердились в каталоге Deezer: " + "; ".join(label((item["artist"], item["title"])) for item in bad.values()))
    return {key: item for key, item in merged.items() if key not in bad}


def described(item):
    """Трек в том виде, в каком его получают интерфейс и плейлист."""
    reason = "Песня исполнителя" if item.get("own") else f"Похоже на {label(item['seeds'][0])}"
    return {"artist": item["artist"], "title": item["title"], "match": None, "url": item["url"],
            "source": f"{reason} · {', '.join(NAMES[name] for name in item['sources'])}"}


def remember_shown(chosen):
    now = time.time()
    with connect() as db:
        db.execute("DELETE FROM wave_shown WHERE shown<?", (now - SHOWN_DAYS * 86400,))
        db.executemany("INSERT INTO wave_shown(key,shown) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET shown=excluded.shown",
                       [(key, now) for key, _ in chosen])


def stream(tasks, keys, shown, level, limit, pool, send, job, before=()):
    """Отдавать треки в send, как только ответили об очередной отправной точке, не дожидаясь остальных.

    От каждой точки сразу берётся равная доля списка, недобранное добавляется в конце из всех ответов.
    before — уже выбранное раньше, входит в limit. Вернуть (выбранное, число вариантов, были ли опоздавшие). Если send вернул False, подбор прекращается.
    """
    share, results, chosen, late = -(-(limit - len(before)) // len(tasks)), [], list(before), False

    def fresh():
        taken = {key for key, _ in chosen}
        return {key: item for key, item in rank(results, level).items() if key not in keys and key not in taken}

    def give(pairs):
        chosen.extend(pairs)
        return not pairs or send([item for _, item in pairs])

    try:
        for task in as_completed(tasks, timeout=DEADLINE):
            seed = tasks[task]
            results.append((seed, task.result()))
            job.consider(results[-1][1])
            mine = [(key, item) for key, item in fresh().items() if seed in item["seeds"] and key not in shown]
            # Проверять все варианты долго: хватит лучших с запасом.
            best = dict(sorted(mine, key=lambda pair: -pair[1]["score"])[:share * 4])
            count = min(share, limit - len(chosen))
            if count and not give(select(verified(best, pool, job), {}, count, [item for _, item in chosen])):
                return chosen, len(chosen) + len(fresh()), late
            if len(chosen) >= limit:
                break  # Список полон: остальных спрашивать незачем.
    except LateAnswers:
        late = True
    left = fresh()
    total = len(chosen) + len(left)
    if len(chosen) < limit:
        give(select(verified(left, pool, job), shown, limit - len(chosen), [item for _, item in chosen]))
    return chosen, total, late


def collect_mixed(seed, source, count, report, pool):
    """Ответ одного источника для «Всех источников».

    Лучшие ролики YouTube сверяются с каталогом сразу, в потоке источника: остальные источники этого не ждут.
    """
    found = report.ask(source, *seed)
    doubtful = [item for item in found if item.get("check") and track_key(item["artist"], item["title"]) not in report.excluded][:count]
    if not doubtful:
        return found
    good = verified({track_key(item["artist"], item["title"]): {**item, "score": -place} for place, item in enumerate(doubtful)}, pool, report)
    result = []
    for item in found:
        if item not in doubtful:
            result.append(item)
        elif track_key(item["artist"], item["title"]) in good:
            result.append({**item, "check": False})
    return result


def ask_all(seeds, shares, limit, job, pools, checks):
    """Спросить сразу все источники с ненулевой долей. Вернуть {задача: (отправная точка, источник)}.

    У каждого источника свои потоки, поэтому медленный не задерживает остальных.
    """
    tasks = {}
    for source, quota in split(limit, shares).items():
        if not shares[source]:
            continue
        if source not in pools:
            pools[source] = ThreadPoolExecutor(WORKERS)
        # Чем больше треков нужно от медленного источника, тем больше точек он получает.
        mine = seeds[:max(RESERVE_SEEDS[source], 2 * quota)] if source in RESERVE_SEEDS else seeds
        count = 4 * max(1, -(-quota // len(mine)))
        for seed in mine:
            tasks[pools[source].submit(collect_mixed, seed, source, count, job, checks)] = (seed, source)
    return tasks


def mix(tasks, keys, shown, shares, level, limit, pool, send, job, before=()):
    """Набрать список из всех источников сразу, соблюдая их доли. Вернуть то же, что stream.

    С send трек уходит дальше, как только он одобрен, от какого бы источника ни пришёл, пока доля источника
    не выбрана. Без send сначала дожидаемся всех ответов. Недобор источника делят остальные по своим долям.
    """
    shares = {source: share for source, share in shares.items() if share}
    waiting = {source: sum(name == source for _, name in tasks.values()) for source in shares}
    given, dry, approved = dict.fromkeys(shares, 0), set(), set()
    results, chosen, late = [], list(before), False

    def quotas():
        """Сколько треков взять от каждого источника с учётом тех, кому больше нечего предложить."""
        left = limit - len(before) - sum(given[source] for source in dry)
        return {**given, **split(left, {source: share for source, share in shares.items() if source not in dry})}

    def fresh():
        taken = {key for key, _ in chosen}
        found = {key: item for key, item in rank(results, level).items() if key not in keys and key not in taken}
        for key in approved & set(found):
            found[key]["check"] = False
        return found

    def unchecked(found):
        return {key: item for key, item in found.items() if item.get("check") and key not in job.rejected}

    def ready():
        return {key: item for key, item in fresh().items() if key not in shown and not item.get("check")}

    def give(pairs):
        return not pairs or not send or send([item for _, item in pairs])

    def settle():
        """Добрать доли источников, которые уже ответили обо всём, чередуя источники."""
        done = [source for source in shares if not waiting[source] and source not in dry]
        if not done:
            return []
        found, added = ready(), []
        lanes = {source: select({key: item for key, item in found.items() if source in item["sources"]}, {}, len(found),
                                [item for _, item in chosen]) for source in done}
        while len(chosen) < limit:
            wanted = quotas()
            short = [source for source in done if source not in dry and given[source] < wanted[source]]
            if not short:
                break
            source = min(short, key=lambda name: given[name] / shares[name])
            taken, artists_taken = {key for key, _ in chosen}, [norm(item["artist"]) for _, item in chosen]
            pair = next((pair for pair in lanes[source] if pair[0] not in taken
                         and artists_taken.count(norm(pair[1]["artist"])) < PER_ARTIST), None)
            if pair:
                given[source] += 1
                chosen.append(pair)
                added.append(pair)
                continue
            more = {key: item for key, item in unchecked(fresh()).items() if source in item["sources"] and key not in shown}
            if not more:
                dry.add(source)
            elif any(waiting.values()):
                # Проверка остановила бы приём ответов: отложим её до последнего из них.
                done.remove(source)
            else:
                best = dict(sorted(more.items(), key=lambda pair: -pair[1]["score"])[:2 * limit])
                good = verified(best, pool, job)
                approved.update(good)
                if not good:
                    dry.add(source)
                lanes[source] = select(good, {}, len(good), [item for _, item in chosen])
        return added

    def outcome():
        job.note("Взято из источников: " + ", ".join(f"{NAMES[source]} — {count}" for source, count in given.items()))
        left = fresh()
        # Ролик, не найденный в каталоге, мог прийти и из другого источника: тогда он отсеян не поэтому.
        job.considered.update(job.rejected)
        job.rejected.difference_update(key for key, item in left.items() if not item.get("check"))
        return chosen, len(chosen) + len(left), late

    def accept(task):
        seed, source = tasks[task]
        waiting[source] -= 1
        results.append((seed, {source: task.result()}))
        job.consider(results[-1][1])
        return seed, source

    until, pending = time.monotonic() + DEADLINE, set(tasks)
    while pending and len(chosen) < limit:
        done, pending = wait(pending, timeout=max(0, until - time.monotonic()), return_when=FIRST_COMPLETED)
        if not done:
            late = True
            break
        for task in done:
            seed, source = accept(task)
            need = min(quotas()[source] - given[source], limit - len(chosen))
            if not send or need <= 0:
                continue
            # Равная доля от каждой точки, о которой источник ещё не ответил: так список разнообразнее.
            count = min(need, -(-need // (waiting[source] + 1)))
            pairs = select({key: item for key, item in ready().items() if source in item["sources"] and seed in item["seeds"]},
                           {}, count, [item for _, item in chosen])
            given[source] += len(pairs)
            chosen.extend(pairs)
            if not give(pairs):
                return outcome()
        if send and not give(settle()):
            return outcome()
    waiting = dict.fromkeys(shares, 0)
    if not give(settle()):
        return outcome()
    if len(chosen) < limit:
        # Свежего проверенного не хватило: сверяем оставшиеся ролики и добираем показанное раньше.
        left = {key: item for key, item in fresh().items() if not (item.get("check") and key in job.rejected)}
        pairs = select(verified(left, pool, job), shown, limit - len(chosen), [item for _, item in chosen])
        for _, item in pairs:
            given[item["sources"][0]] += 1
        chosen.extend(pairs)
        give(pairs)
    return outcome()


def checked(limit, level, source, shares=None):
    if level not in LEVELS:
        raise ValueError("Неизвестная настройка известности.")
    if source not in ("auto", "all") and source not in NAMES:
        raise ValueError("Неизвестный источник.")
    if source == "all":
        shares = source_shares() if shares is None else checked_shares(shares)
    return max(1, min(50, int(limit))), level, source, shares


# Идущие подборы с поиском: {плейлист: {"key": номер, "about": о чём}}. «Моя волна» и волна по запросу друг друга не ждут.
running, running_lock, store_lock = {}, threading.Lock(), threading.Lock()


def current_run(playlist_id=PLAYLIST_ID):
    """Номер подбора с поиском, который идёт сейчас, или None."""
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
    """То же для любой волны; запрошенная пользователем важнее."""
    return current_run(REQUEST_PLAYLIST_ID) or current_run()


def start(limit=25, level="known", source="auto", download=True, job_id=None, shares=None, about=None, recent=None):
    """Подбирать в фоне и сразу отправлять найденное в очередь. Вернуть (номер, новый ли это подбор).

    Повторная команда во время подбора не запускает второй: плеер может прислать её несколько раз.
    Волна о другом треке или исполнителе заменяет ту, что ещё подбирается.
    recent — это продолжение волны job_id о about, а в нём прослушанные из неё треки. Ни одну волну оно не заменяет,
    а новый заказ прекращает его, даже если он о том же.
    """
    options, about = checked(limit, level, source, shares), checked_about(about)
    playlist_id = playlist_of(about)[0]
    key = job_id or uuid.uuid4().hex
    drop_stuck(playlist_id)
    with running_lock:
        before = running.get(playlist_id)
        if before and (recent is not None or before["about"] == about and not before["refill"]):
            return before["key"], False
        running[playlist_id] = {"key": key, "about": about, "refill": recent is not None, "at": time.monotonic()}
    try:
        with state.lock:
            epoch = state.stop_epoch
        if recent is None:
            portions.begin(key)
        else:
            portions.reopen(key)
        threading.Thread(target=run, args=(key, start_job(key, about), options, download, epoch, about, recent), daemon=True).start()
    except Exception:
        finish_run(playlist_id, key)
        raise
    return key, True


def finish_run(playlist_id, key):
    with running_lock:
        if running.get(playlist_id, {}).get("key") == key:
            del running[playlist_id]


def run(key, job, options, download, epoch, about=None, recent=None):
    batch, (playlist_id, title) = (str(uuid.uuid4()), time.time()), playlist_of(about)

    def send(items):
        # Проверка и запись вместе: иначе прежняя волна могла бы дописать треки в уже начатую новую.
        with store_lock:
            with state.lock:
                stopped = state.stop_epoch != epoch
            # Выбранное вручную тоже начинает волну заново, но подбором не числится.
            replaced = current_run(playlist_id) != key or recent is not None and settings()["wave_request_run"] != key
            if stopped or replaced:
                job.note("Поиск остановлен, подбор прекращён" if stopped else "Начата другая волна, этот подбор прекращён")
                return False
            items = [described(item) for item in items]
            if about:
                playlists.start_request(key, batch[1], about)
            name = playlists.unique_playlist_name(title, playlist_id)
            # Плейлист хранит весь текущий список, поэтому каждый раз записывается вместе с уже переданным.
            stored = playlists.store_recommendation_playlist([*job.items, *items], playlist_id, name, "wave")
            playlists.queue_recommendations(stored[-len(items):], download=download, batch=batch)
            portions.add(key, stored[-len(items):])
        with job.lock:
            job.items.extend(items)
        job.note(f"Отправлено на поиск: {', '.join(label((item['artist'], item['title'])) for item in items)}")
        job.flush()
        return True

    try:
        result = recommend(*options, job=job, send=send, about=about, recent=recent)
        if not result.pop("items") and (reasons := {row["error"] for row in job.sources() if row["error"]}) and not job.offers_found():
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


def own_part(artist, source, shares, level, limit, keys, shown, job):
    """(песни самого исполнителя для начала волны, отправные точки из его популярных песен)."""
    order = [source] if source in ("yandex", "deezer") else [
        name for name in ("yandex", "deezer") if source == "auto" or source == "all" and shares[name]] or ["deezer"]
    for name in order:
        songs = job.ask(name, artist, "", lambda name=name: wave_sources.own_songs(name, artist))
        if songs:
            break
    else:
        return [], [(artist, "")]
    job.consider({name: songs})
    found = {key: {**item, "own": True} for key, item in rank([((artist, ""), {name: songs})], level).items() if key not in keys}
    best = sorted(found.items(), key=lambda pair: (shown.get(pair[0], 0), -pair[1]["score"]))
    popular = songs[:10]
    return best[:max(1, limit // OWN_SHARE)], [(artist, item["title"]) for item in random.sample(popular, min(5, len(popular)))]


def neighbours(job, chosen, artist):
    """Лучшие находки разных исполнителей: от них волна расходится дальше. Уже знакомые треки тоже годятся."""
    with job.lock:
        offers = [(seed, {source: found}) for seed, source, found in job.offers]
    others = sorted(rank(offers, "mixed").items(), key=lambda pair: -pair[1]["score"])
    picked, used = [], {norm(artist)}
    for item in [item for _, item in chosen] + [item for _, item in others if not item.get("check")]:
        if len(picked) < NEAR and norm(item["artist"]) not in used:
            used.add(norm(item["artist"]))
            picked.append((item["artist"], item["title"]))
    return picked


class Weave:
    """Вставляет песни самого исполнителя между похожими: первой и затем через каждые три."""

    def __init__(self, own, send):
        self.own, self.send, self.count, self.stopped = list(own), send, 0, False

    def mixed(self, items):
        result = []
        for item in items:
            if self.own and self.count % (OWN_SHARE - 1) == 0:
                result.append(self.own.pop(0)[1])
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


def recommend(limit=25, level="known", source="auto", shares=None, job_id=None, job=None, send=None, about=None, recent=None):
    """Подобрать треки. Без send ничего не ищет в Soulseek и не ставит в очередь. about — волна по треку, исполнителю или избранному.

    recent — прослушанные треки этой волны: вторая половина списка подбирается похожей на случайные из них.
    """
    limit, level, source, shares = checked(limit, level, source, shares)
    about = checked_about(about)
    job, notes, share = job or start_job(job_id, about), [], history_share()
    kind = about["kind"] if about else None
    recent = random.sample(recent, min(RECENT_SEEDS, len(recent))) if recent else []
    goal = (limit + 1) // 2 if recent else limit   # столько подбирается от исходного трека
    job.begin("Читаю историю прослушиваний")
    with connect() as db:
        history = [tuple(row) for row in db.execute("SELECT artist,title,plays,last_played FROM wave_history ORDER BY plays DESC")]
    imported = len(history)
    try:
        # Ноль означает подбор только по списку исполнителей: прослушивания не читаются вовсе.
        history = navidrome_history() + history if share else []
        job.note(f"Песен в истории: Navidrome — {len(history) - imported}, из файла — {imported}" if share else "Прослушивания не учитываются")
    except Exception as exc:
        log.warning("Could not read Navidrome history: %s", exc)
        notes.append(f"Историю Navidrome прочитать не удалось: {exc}")
        job.note(notes[-1])
    known, own = set(), []
    try:
        if kind == "starred":
            seeds, known = starred_seeds()
        elif about:
            seeds = [(about["artist"], about["title"])]
            known = {track_key(*seeds[0])} if about["title"] else set()
        else:
            seeds = choose_seeds(history, artists(), share)
            if not seeds:
                raise ValueError("Добавьте любимых исполнителей или загрузите историю прослушиваний.")
    except ValueError as exc:
        job.note(str(exc))
        raise
    if source in NAMES:
        with down_lock:
            down.pop(source, None)
    if about:
        job.note(f"Волна по {about_text(about)}")
    keys, shown = excluded_keys(history)
    keys |= known
    job.excluded, job.shown = keys, shown
    if kind == "artist":
        job.begin("Ищу песни исполнителя")
        own, seeds = own_part(about["artist"], source, shares, level, goal, keys, shown, job)
    job.note("Отталкиваюсь от: " + ", ".join(map(label, seeds)))
    job.begin("Спрашиваю источники о похожем")
    pools = {"seeds": ThreadPoolExecutor(WORKERS), "inner": ThreadPoolExecutor(24)}
    outer, inner = pools["seeds"], pools["inner"]
    weave = Weave(own, send)
    push, tasks, total, late = weave if send else None, {}, 0, False
    if source == "all":
        job.note("Доли источников: " + ", ".join(f"{NAMES[name]} — {part}%" for name, part in shares.items()))

    def ask_about(seeds, count, keys, shown, before=()):
        """Спросить о похожем на seeds и дополнить before до count треков."""
        nonlocal total, late
        if source == "all":
            asked = ask_all(seeds, shares, count - len(before), job, pools, inner)
        else:
            asked = {outer.submit(collect, seed, source, job, inner): seed for seed in seeds}
        tasks.update(asked)
        if source == "all":
            chosen, total, slow = mix(asked, keys, shown, shares, level, count, inner, push, job, before)
        elif send:
            chosen, total, slow = stream(asked, keys, shown, level, count, inner, push, job, before)
        else:
            done, slow = wait(asked, timeout=DEADLINE)
            results = [(asked[task], task.result()) for task in asked if task in done]
            for _, found in results:
                job.consider(found)
            taken = {key for key, _ in before}
            merged = {key: item for key, item in rank(results, level).items() if key not in keys and key not in taken}
            doubtful = sum(bool(item.get("check")) for item in merged.values())
            if doubtful:
                job.begin(f"Сверяю ролики YouTube с каталогом Deezer: {min(doubtful, 80)}")
            merged = verified(merged, inner, job)
            total = len(before) + len(merged)
            chosen = [*before, *select(merged, shown, count - len(before), [item for _, item in before])]
        late = late or bool(slow)
        return chosen

    try:
        if kind in ("track", "artist"):
            # Сначала самое близкое, без повторов показанного; затем похожее на лучшие находки.
            # В волне по треку им оставлена половина списка, по исполнителю — только недобор.
            # При пополнении прослушанные треки уже дают разнообразие, и от исходного берётся только близкое.
            near = (limit + 1) // 2 if kind == "track" else goal
            chosen = ask_about(seeds, near, keys | set(shown), {}, own) if len(own) < near else own
            if len(chosen) < goal and not weave.stopped:
                further = neighbours(job, chosen[len(own):], about["artist"])
                if further:
                    job.note("Иду дальше от находок: " + ", ".join(map(label, further)))
                seeds = seeds + further
                chosen = ask_about(seeds, goal, keys, shown, chosen)
        else:
            chosen = ask_about(seeds, goal, keys, shown)
        if recent and not weave.stopped:
            job.note("Вторая половина — похожее на прослушанное в этой волне: " + ", ".join(map(label, recent)))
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
        job.note(f"Источники не нашли ничего похожего. {f'Причина: {reasons}' if reasons else 'Проверьте написание или выберите другой источник.'}")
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
