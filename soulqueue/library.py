"""Песни библиотеки Navidrome, которые ни разу не слушали: «Моя волна» подмешивает их к новым, ничего не скачивая.

Файлы остаются на своих местах, а в плейлист попадает путь к ним. Библиотека бывает шире папки плейлистов, которую
видит сервис, поэтому путь считается от этой папки и может начинаться с «../»; номер песни в Navidrome хранится рядом.
"""
import logging
import posixpath
import random
import threading
import time

from . import navidrome, playlists, prefs
from .db import as_person, connect
from .wave_sources import norm, track_key

log = logging.getLogger("soulqueue")
RANDOM_SONGS, LEAST_PLAYED = 300, 1000   # столько песен просматривается: случайных и, если их не хватило, наименее прослушанных
release_lock = threading.Lock()


def home():
    """Папка плейлистов, как её видит Navidrome, или None, если он ещё не прочитал ни одного плейлиста сервиса."""
    with connect() as db:
        files = [f"{playlists.safe_playlist_folder(row['name'])}.m3u" for row in db.execute("SELECT name FROM recommendation_playlists")]
    with as_person(""):   # Чужие плейлисты видит только владелец.
        found = navidrome.native_call("GET", "playlist")
    return next((posixpath.dirname(one["path"]) for one in found if one.get("path")
                 and any(navidrome.same_path(one["path"], file) for file in files)), None)


def path_from(base, song):
    """Путь к файлу песни от папки плейлистов или None, если его не узнать."""
    root, path = song.get("libraryPath"), song.get("path")
    if not root or not path or not path.isprintable():
        return None
    return posixpath.relpath(posixpath.join(root, path), base)


def unheard(count, memory):
    """До count случайных песен разных исполнителей, которые не слушали ни разу: [(ключ, песня в виде находки подбора)].

    Пролистанные и недавно бывшие в волнах отдыхают столько же, сколько остальные треки: правила берутся из memory.
    """
    if not count or not navidrome.configured():
        return []
    if not (base := home()):
        raise RuntimeError("Navidrome ещё не прочитал плейлисты сервиса")
    picked, artists = [], set()
    for params in ({"_sort": "random", "_end": RANDOM_SONGS}, {"_sort": "playCount", "_order": "ASC", "_end": LEAST_PLAYED}):
        songs = navidrome.native_songs(_start=0, **params)
        for song in random.sample(songs, len(songs)):
            artist, title = song.get("artist") or "", song.get("title") or ""
            key = track_key(artist, title)
            if (song.get("playCount") or song.get("missing") or not norm(artist) or not norm(title) or norm(artist) in artists
                    or key in memory.banned or key in memory.early or key in memory.familiar
                    or random.random() >= memory.weights.get(key, 1) or not (path := path_from(base, song))):
                continue
            artists.add(norm(artist))
            picked.append((key, {"artist": artist, "title": title, "url": "", "popularity": None, "seeds": [(artist, title)],
                                 "sources": [], "navidrome_id": song["id"], "library_path": path}))
            if len(picked) == count:
                return picked
    return picked


def resolve(items):
    """Дописать пути песням библиотеки, присланным из веб-интерфейса только с номером. Исчезнувшие становятся обычными треками."""
    wanted = [item["navidrome_id"] for item in items if item.get("navidrome_id")]
    if not wanted:
        return items
    base = home()
    songs = {song["id"]: song for song in navidrome.native_songs(id=wanted, _start=0, _end=len(wanted))} if base else {}
    result = []
    for item in items:
        song = songs.get(item.pop("navidrome_id", None))
        path = song and not song.get("missing") and path_from(base, song)
        result.append({**item, "navidrome_id": song["id"], "library_path": path} if path else item)
    return result


def attach(items):
    """Записать рекомендациям, что файл у них уже есть: тогда их не ищут и не скачивают."""
    with connect() as db:
        db.executemany("UPDATE recommendation_items SET local_path=? WHERE id=?",
                       [(item["library_path"], item["id"]) for item in items if item.get("library_path")])


def put(playlist_id, items):
    """Положить песни в плейлист сразу, без ожидания остальных."""
    chosen = [item for item in items if item.get("library_path")]
    if not chosen:
        return
    with playlists.playlist_sync_lock, connect() as db:
        for item in chosen:
            playlists.renew_entry(db, playlist_id, item["library_path"], f"{item['artist']} - {item['title']}", None, item["navidrome_id"])
    playlists.sync_navidrome_playlist()


def waiting(playlist_id):
    """Сколько песен библиотеки уже выбрано, но ещё ждёт своего места в плейлисте."""
    with connect() as db:
        return db.execute("SELECT COUNT(*) FROM wave_portion_items WHERE library_playlist=? AND path IS NULL AND gone=0",
                          (playlist_id,)).fetchone()[0]


def release(playlist_id):
    """Поставить в плейлист выбранные песни библиотеки, которым пришла очередь.

    Файлы у них уже есть, и без этого они встали бы все подряд, раньше скачиваемых. Поэтому следующая встаёт после
    нескольких скачанных; сразу — если слушать нечего или скачивать больше нечего.
    """
    placed = False
    with release_lock:
        while _place_next(playlist_id):
            placed = True
    if placed:
        playlists.sync_navidrome_playlist()


def _place_next(playlist_id):
    percent = prefs.number("unheard")
    between = max(0, round(100 / percent) - 1) if percent else 0
    with playlists.playlist_sync_lock, connect() as db:
        # Выбранное для прежней волны в начатую заново не попадает.
        db.execute("UPDATE wave_portion_items SET gone=1 WHERE library_playlist=? AND path IS NULL AND file_at<?",
                   (playlist_id, playlists.begun_at(playlist_id)))
        row = db.execute("""SELECT * FROM wave_portion_items WHERE library_playlist=? AND path IS NULL AND gone=0
            ORDER BY id LIMIT 1""", (playlist_id,)).fetchone()
        if not row:
            return False
        fresh = db.execute("SELECT COUNT(*) FROM playlist_entries WHERE playlist_id=? AND removed_at IS NULL AND heard_at IS NULL",
                           (playlist_id,)).fetchone()[0]
        since = db.execute("""SELECT COUNT(*) FROM playlist_entries WHERE playlist_id=:id AND position>
            (SELECT COALESCE(MAX(position),0) FROM playlist_entries WHERE playlist_id=:id AND navidrome_id IS NOT NULL)""",
                           {"id": playlist_id}).fetchone()[0]
        busy = db.execute(f"SELECT 1 FROM tracks t WHERE playlist_id=? AND created>=? AND {playlists.UNFINISHED} LIMIT 1",
                          (playlist_id, playlists.begun_at(playlist_id))).fetchone()
        if fresh and busy and since < between:
            return False
        playlists.renew_entry(db, playlist_id, row["library_path"], f"{row['artist']} - {row['title']}", None, row["navidrome_id"])
        db.execute("UPDATE wave_portion_items SET path=library_path,file_at=? WHERE id=?", (time.time(), row["id"]))
    return True


def drop_missing(entries):
    """Убрать из плейлиста песни, которых в библиотеке больше нет: сервис не видит их файлов и узнаёт об этом из Navidrome."""
    outside = {entry["navidrome_id"]: entry["id"] for entry in entries if playlists.outside(entry["path"]) and not entry["heard_at"]}
    if not outside:
        return
    try:
        songs = navidrome.native_songs(id=list(outside), _start=0, _end=len(outside))
    except RuntimeError as exc:
        log.warning("Could not check library songs: %s", exc)
        return
    there = {song["id"] for song in songs if not song.get("missing")}
    if gone := [entry for song, entry in outside.items() if song not in there]:
        playlists.hide_entries(gone)
