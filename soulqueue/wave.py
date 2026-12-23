"""«Волна»: подбор похожих треков по прослушиваниям и любимым исполнителям."""
import csv
import io
import json
import logging
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait

from . import navidrome, wave_sources
from .db import connect, save_settings, settings
from .wave_sources import NAMES, SourceError, norm, track_key

log = logging.getLogger("soulqueue")
PLAYLIST_ID = "my_wave"
PLAYLIST_NAME = "Моя волна"
RESERVES = ("deezer", "listenbrainz", "youtube")
LEVELS = ("known", "mixed", "rare")
SEEDS = 10
ENOUGH = 8          # столько вариантов на одну отправную точку достаточно, чтобы не спрашивать запасные источники
PER_ARTIST = 2
DEADLINE = 25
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


def navidrome_history():
    """Песни из недавних и частых альбомов и любимые песни Navidrome."""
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

    def call(method, **params):
        return navidrome.navidrome_call(method, wait_seconds=4, **params)

    def add(song, bonus=0):
        artist, title = song.get("artist"), song.get("title")
        if not artist or not title:
            return
        played = _date(str(song.get("played") or "")[:19].replace("T", " "))
        songs[track_key(artist, title)] = (artist, title, int(song.get("playCount") or 0) + bonus, played)

    albums = {}
    for kind in ("recent", "frequent"):
        albums.update({album["id"]: album for album in call("getAlbumList2", type=kind, size=12).get("albumList2", {}).get("album") or []})
    with ThreadPoolExecutor(8) as pool:
        for album in pool.map(lambda key: call("getAlbum", id=key).get("album", {}), albums):
            for song in album.get("song") or []:
                if song.get("playCount"):
                    add(song)
    for song in call("getStarred2").get("starred2", {}).get("song") or []:
        add(song, bonus=5)
    return list(songs.values())


# Подбор

def history_seeds():
    return max(0, min(SEEDS, int(settings()["wave_history_seeds"])))


def choose_seeds(history, names, from_history=6, count=SEEDS):
    """Отправные точки: любимое, недавнее и случайное из истории, остальное — исполнители из списка."""
    chosen, used = [], set()

    def take(artist, title):
        if norm(artist) and norm(artist) not in used:
            used.add(norm(artist))
            chosen.append((artist, title))

    if history and from_history:
        wanted = from_history if names else count
        best = sorted(history, key=lambda row: -row[2])[:100]
        recent = sorted(history, key=lambda row: -row[3])[:100]
        pools = [random.sample(rows, len(rows)) for rows in (best, recent, history[:5000])]
        while len(chosen) < wanted and any(pools):
            for rows in pools:
                if rows and len(chosen) < wanted:
                    take(*rows.pop()[:2])
    for name in random.sample(names, len(names)):
        if len(chosen) >= count:
            break
        take(name, "")
    return chosen


def label(seed):
    return " — ".join(part for part in seed if part)


class Job:
    """Ход одного подбора: что делается сейчас, что уже сделано и что ответил каждый источник."""

    def __init__(self):
        self.lock, self.started, self.stage = threading.Lock(), time.monotonic(), "Начинаю"
        self.log, self.active = [], {}
        self.rows = {name: {"name": title, "asked": 0, "answered": 0, "tracks": 0, "error": None} for name, title in NAMES.items()}

    def seconds(self):
        return round(time.monotonic() - self.started, 1)

    def note(self, text):
        with self.lock:
            self.log.append({"at": self.seconds(), "text": text})

    def begin(self, stage):
        self.stage = stage
        self.note(stage)

    def sources(self):
        return [dict(row) for row in self.rows.values() if row["asked"] or row["error"]]

    def snapshot(self):
        with self.lock:
            return {"stage": self.stage, "seconds": self.seconds(), "active": list(self.active.values()),
                    "sources": self.sources(), "log": list(self.log)}

    def fail(self, source, seed, reason):
        with self.lock:
            repeated, self.rows[source]["error"] = self.rows[source]["error"] == reason, reason
        if not repeated:
            self.note(f"{reason} (запрос по «{label(seed)}»)")
        return []

    def ask(self, source, artist, title):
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
        wave_sources.current.report = show
        show("отправляю запрос")
        with self.lock:
            self.rows[source]["asked"] += 1
        try:
            found = wave_sources.similar(source, artist, title, random.choice)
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
        self.note(f"{prefix}вариантов {len(found)}, {time.monotonic() - started:.1f} с")
        return found


jobs, jobs_lock = {}, threading.Lock()


def start_job(key):
    job = Job()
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


def collect(seed, source, report, pool):
    """Кандидаты для одной отправной точки. В режиме auto запасные источники нужны, только если Яндекса мало."""
    if source != "auto":
        return {source: report.ask(source, *seed)}
    found = {"yandex": report.ask("yandex", *seed)}
    if len(found["yandex"]) < ENOUGH:
        tasks = {name: pool.submit(report.ask, name, *seed) for name in RESERVES}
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
                entry["scores"].append(score)
                entry["check"] = entry.get("check", False) and item.get("check", False)
                if seed not in entry["seeds"]:
                    entry["seeds"].append(seed)
                if source not in entry["sources"]:
                    entry["sources"].append(source)
    for entry in merged.values():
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


def select(merged, shown, limit):
    """Набрать список по кругу между отправными точками, не больше PER_ARTIST песен исполнителя."""
    chosen, per_artist = [], {}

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


def verified(merged, pool):
    """Проверить по каталогу лучшие треки, известные только YouTube: там много случайных роликов."""
    doubtful = sorted((pair for pair in merged.items() if pair[1].get("check")), key=lambda pair: -pair[1]["score"])[:80]
    if not doubtful:
        return merged

    tasks = {pool.submit(wave_sources.deezer_has, item["artist"], item["title"]): key for key, item in doubtful}
    done, _ = wait(tasks, timeout=RESERVE_WAIT)
    answered = [task for task in done if not task.exception()]
    if not answered:
        return merged  # Каталог недоступен: лучше непроверенный список, чем пустой.
    good = {tasks[task] for task in answered if task.result()}
    return {key: item for key, item in merged.items() if not item.get("check") or key in good}


active, active_lock, warming = {"waves": 0}, threading.Lock(), threading.Lock()


def warm_up(names):
    """После подбора спокойно, по одному запросу, дочитать каталоги Deezer: следующий подбор возьмёт их из памяти."""
    if not warming.acquire(blocking=False):
        return
    try:
        for name in names:
            found = wave_sources.deezer_artist(name)
            related = wave_sources.deezer_get(f"/artist/{found['id']}/related", limit=20)[:8] if found else []
            for near in ([found] if found else []) + related:
                if active["waves"]:
                    return  # Пользователь снова подбирает: не занимаем лимит запросов.
                wave_sources.deezer_top(near["id"])
                time.sleep(.1)
    except Exception as exc:
        log.info("Wave warm-up stopped: %s", exc)
    finally:
        warming.release()


def start_warm_up():
    threading.Thread(target=warm_up, args=(artists(),), name="wave-warm-up", daemon=True).start()


def recommend(limit=25, level="known", source="auto", job_id=None):
    """Подобрать треки. Ничего не ищет в Soulseek и не ставит в очередь."""
    with active_lock:
        active["waves"] += 1
    try:
        result = _recommend(limit, level, source, job_id)
    finally:
        with active_lock:
            active["waves"] -= 1
    if any(row["name"] == NAMES["deezer"] and row["tracks"] for row in result["sources"]):
        start_warm_up()
    return result


def _recommend(limit, level, source, job_id):
    if level not in LEVELS:
        raise ValueError("Неизвестная настройка известности.")
    if source != "auto" and source not in NAMES:
        raise ValueError("Неизвестный источник.")
    limit = max(1, min(50, int(limit)))
    job, notes, count = start_job(job_id), [], history_seeds()
    job.begin("Читаю историю прослушиваний")
    with connect() as db:
        history = [tuple(row) for row in db.execute("SELECT artist,title,plays,last_played FROM wave_history ORDER BY plays DESC")]
    imported = len(history)
    try:
        # Ноль означает подбор только по списку исполнителей: прослушивания не читаются вовсе.
        history = navidrome_history() + history if count else []
        job.note(f"Песен в истории: Navidrome — {len(history) - imported}, из файла — {imported}" if count else "Прослушивания не учитываются")
    except Exception as exc:
        log.warning("Could not read Navidrome history: %s", exc)
        notes.append(f"Историю Navidrome прочитать не удалось: {exc}")
        job.note(notes[-1])
    seeds = choose_seeds(history, artists(), count)
    if not seeds:
        raise ValueError("Добавьте любимых исполнителей или загрузите историю прослушиваний.")
    if source != "auto":
        with down_lock:
            down.pop(source, None)
    job.note("Отталкиваюсь от: " + ", ".join(map(label, seeds)))
    job.begin("Спрашиваю источники о похожем")
    outer, inner = ThreadPoolExecutor(SEEDS), ThreadPoolExecutor(24)
    try:
        tasks = {outer.submit(collect, seed, source, job, inner): seed for seed in seeds}
        done, late = wait(tasks, timeout=DEADLINE)
        results = [(tasks[task], task.result()) for task in tasks if task in done]
        if late:
            notes.append("Часть источников отвечала слишком долго, список собран без них.")
        keys, shown = excluded_keys(history)
        merged = {key: item for key, item in rank(results, level).items() if key not in keys}
        checked = sum(bool(item.get("check")) for item in merged.values())
        if checked:
            job.begin(f"Сверяю ролики YouTube с каталогом Deezer: {min(checked, 80)}")
        merged = verified(merged, inner)
    finally:
        outer.shutdown(wait=False, cancel_futures=True)
        inner.shutdown(wait=False, cancel_futures=True)
    chosen = select(merged, shown, limit)
    job.begin("Собираю список")
    job.note(f"Вариантов {len(merged)}, выбрано {len(chosen)}")
    now = time.time()
    with connect() as db:
        db.execute("DELETE FROM wave_shown WHERE shown<?", (now - SHOWN_DAYS * 86400,))
        db.executemany("INSERT INTO wave_shown(key,shown) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET shown=excluded.shown",
                       [(key, now) for key, _ in chosen])
    items = []
    for _, item in chosen:
        seed = " — ".join(part for part in item["seeds"][0] if part)
        items.append({"artist": item["artist"], "title": item["title"], "match": None, "url": item["url"],
                      "source": f"Похоже на {seed} · {', '.join(NAMES[name] for name in item['sources'])}"})
    report = job.snapshot()
    return {"items": items, "sources": report["sources"], "notes": notes, "seconds": report["seconds"], "log": report["log"],
            "seeds": [label(seed) for seed in seeds]}
