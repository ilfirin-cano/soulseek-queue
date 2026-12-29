"""Плейлисты рекомендаций: хранение, постановка в очередь и файлы M3U."""
import hashlib
import json
import logging
import os
import pathlib
import re
import threading
import time
import uuid

from . import navidrome, state
from .config import (AUDIO_EXTS, DOWNLOAD_DESTINATION_PATH, DOWNLOADS_PLAYLIST_ID, DOWNLOADS_PLAYLIST_NAME,
                     NAVIDROME_MUSIC_PATH, NAVIDROME_PLAYLIST_PATH, RECENT_PLAYLIST_ID, RECENT_PLAYLIST_NAME, REQUEST_PLAYLIST_ID,
                     STATUS_GROUPS, WAVE_PLAYLIST_ID, personal_id, split_playlist, sql_list)
from .db import as_person, connect, person, save_settings, settings

log = logging.getLogger("soulqueue")
playlist_sync_lock = threading.Lock()
playlist_seed_lock = threading.Lock()


def own_id(base):
    """Номер личного плейлиста того, для кого идёт работа."""
    return personal_id(base, person.get())


def own_name(name):
    """Название личного плейлиста в сервисе: папки и файлы M3U разных людей не должны совпадать."""
    if not person.get():
        return name
    with connect() as db:
        row = db.execute("SELECT username FROM people WHERE id=?", (person.get(),)).fetchone()
    return f"{name} ({row['username'] if row else person.get()})"


def is_downloads(playlist_id):
    return split_playlist(playlist_id)[0] == DOWNLOADS_PLAYLIST_ID


def recommendation_item_id(item, playlist_id=RECENT_PLAYLIST_ID):
    key = "\0".join((playlist_id, item.get("artist", "").strip().casefold(), item.get("title", "").strip().casefold()))
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]


def recommendation_playlist_name(body):
    custom = str(body.get("name", "")).strip()
    if custom:
        return custom[:120]
    mode = str(body.get("mode", "top_tracks"))
    period_names = {"overall": "за всё время", "12month": "за 12 месяцев", "6month": "за 6 месяцев",
                    "3month": "за 3 месяца", "1month": "за месяц", "7day": "за неделю"}
    period = period_names.get(str(body.get("period", "overall")), str(body.get("period", "overall")))
    query = str(body.get("query", "")).strip()
    artist = str(body.get("artist", "")).strip()
    names = {
        "recent_tracks": RECENT_PLAYLIST_NAME,
        "top_tracks": f"Похожие на топ-треки {period}",
        "loved_tracks": "Похожие на любимые треки",
        "top_artists": f"Треки похожих исполнителей {period}",
        "genre_tracks": f"Треки по тегу {query}",
        "genre_artists": f"Исполнители по тегу {query}",
        "similar_artist": f"Похожие на исполнителя {query}",
        "similar_track": f"Похожие на {artist} — {query}",
    }
    return names.get(mode, "Рекомендации Last.fm")[:120]


def unique_playlist_name(name, playlist_id=None):
    with connect() as db:
        rows = db.execute("SELECT id,name FROM recommendation_playlists").fetchall()
    existing = {safe_playlist_folder(row["name"]).casefold() for row in rows if row["id"] != playlist_id}
    if safe_playlist_folder(name).casefold() not in existing:
        return name
    index = 2
    while True:
        suffix = f" ({index})"
        candidate = name[:120 - len(suffix)] + suffix
        if safe_playlist_folder(candidate).casefold() not in existing:
            return candidate
        index += 1


def store_recommendation_playlist(items, playlist_id, name, category):
    now = time.time()
    with connect() as db:
        db.execute("INSERT INTO recommendation_playlists(id,name,category,updated) VALUES(?,?,?,?) "
                   "ON CONFLICT(id) DO UPDATE SET name=excluded.name,updated=excluded.updated",
                   (playlist_id, name, category, now))
        ids = []
        for position, item in enumerate(items):
            item_id = recommendation_item_id(item, playlist_id)
            ids.append(item_id)
            db.execute("""INSERT INTO recommendation_items
                (id,playlist_id,artist,title,match,source,url,position,created)
                VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                playlist_id=excluded.playlist_id,artist=excluded.artist,title=excluded.title,
                match=excluded.match,source=excluded.source,url=excluded.url,
                position=excluded.position,created=excluded.created""",
                       (item_id, playlist_id, item.get("artist", ""), item.get("title", ""),
                        item.get("match"), item.get("source", ""), item.get("url", ""), position, now))
        if ids:
            placeholders = ",".join("?" for _ in ids)
            db.execute(f"DELETE FROM recommendation_items WHERE playlist_id=? AND id NOT IN ({placeholders})",
                       [playlist_id, *ids])
        else:
            db.execute("DELETE FROM recommendation_items WHERE playlist_id=?", (playlist_id,))
    return [dict(item, id=recommendation_item_id(item, playlist_id)) for item in items]


def order_again(items):
    """Забыть прежнюю загрузку этих рекомендаций: вернувшийся в волну трек ищется и скачивается заново."""
    with connect() as db:
        db.executemany("UPDATE recommendation_items SET track_id=NULL,local_path=NULL WHERE id=?", [(item["id"],) for item in items])


def store_recent_recommendations(items):
    stored = store_recommendation_playlist(items, RECENT_PLAYLIST_ID, RECENT_PLAYLIST_NAME, RECENT_PLAYLIST_ID)
    sync_navidrome_playlist()
    return stored


def library_file(relative):
    """Путь к файлу библиотеки по сохранённому относительному пути или None."""
    if not relative:
        return None
    for value in (DOWNLOAD_DESTINATION_PATH, NAVIDROME_MUSIC_PATH):
        if not value:
            continue
        root = pathlib.Path(value).resolve()
        candidate = (root / pathlib.PurePosixPath(relative)).resolve()
        if candidate.is_relative_to(root) and candidate.is_file():
            return candidate.relative_to(root).as_posix()
    return None


def queue_recommendations(items, start=True, download=True, batch=None, playlist_id=None):
    """Добавить рекомендации или строки пользователя (line) в очередь, связав их с плейлистом.

    batch — (номер, время) списка, который пополняется частями: для очереди это один список.
    playlist_id — куда положить строки пользователя; без него — в «Загрузки» владельца сервиса.
    """
    valid = []
    for item in items:
        if item.get("line"):
            valid.append((item, item["line"]))
            continue
        artist = str(item.get("artist", "")).strip()
        title = str(item.get("title", "")).strip()
        if artist:
            valid.append((item, f"{artist} - {title}" if title else artist))
    if not valid:
        return {"added": 0, "skipped": 0, "resumed": False, "staged": not start}
    batch_id, now = batch or (str(uuid.uuid4()), time.time())
    status = "queued" if start else "staged"
    resumed = state.pause_event.is_set() and start
    added = skipped = 0
    with state.lock:
        if start:
            state.set_paused(False)
        with connect() as db:
            for item, line in valid:
                recommendation_id = item.get("id")
                target = playlist_id
                if recommendation_id:
                    existing = db.execute("SELECT track_id,playlist_id,local_path FROM recommendation_items WHERE id=?", (recommendation_id,)).fetchone()
                    if existing and (existing["track_id"] or library_file(existing["local_path"])):
                        skipped += 1
                        continue
                    if existing:
                        target = existing["playlist_id"]
                track_id = str(uuid.uuid4())
                db.execute("INSERT INTO tracks(id,title,query,status,created,updated,batch_id,download_enabled,recommendation_id,playlist_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                           (track_id, line, line, status, now, now, batch_id, int(download), recommendation_id, target))
                if recommendation_id:
                    db.execute("UPDATE recommendation_items SET track_id=? WHERE id=?", (track_id, recommendation_id))
                added += 1
    if start and added:
        state.queue_event.set()
    if any(item.get("id") for item, _ in valid):
        sync_navidrome_playlist()
    return {"added": added, "skipped": skipped, "resumed": resumed, "staged": not start}


def _playlist_entries(playlist_id):
    """Return existing playlist files in their persistent append order."""
    _seed_playlist_entries(playlist_id)
    root = pathlib.Path(DOWNLOAD_DESTINATION_PATH or NAVIDROME_MUSIC_PATH or ".").resolve()
    with connect() as db:
        order = "position DESC,id DESC" if is_downloads(playlist_id) else "position,id"
        rows = db.execute(f"SELECT * FROM playlist_entries WHERE playlist_id=? AND removed_at IS NULL ORDER BY {order}", (playlist_id,)).fetchall()
    entries = []
    for row in rows:
        candidate = (root / pathlib.PurePosixPath(row["path"])).resolve()
        if candidate.is_relative_to(root) and candidate.is_file():
            item = dict(row)
            item["available"] = True
            entries.append(item)
    return entries


def added_at(entry):
    """Когда трек стал новым для плейлиста: более ранние прослушивания к нему не относятся."""
    return max(entry["created"], entry["fresh_from"] or 0)


def safe_playlist_folder(name):
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", str(name or "")).strip(" .")
    return (cleaned[:120] or "Плейлист")


def _seed_playlist_entries(playlist_id):
    with playlist_seed_lock:
        _seed_playlist_entries_locked(playlist_id)


def _seed_playlist_entries_locked(playlist_id):
    """Import the existing M3U once, then append any legacy files deterministically."""
    root = pathlib.Path(DOWNLOAD_DESTINATION_PATH or NAVIDROME_MUSIC_PATH or ".").resolve()
    with connect() as db:
        playlist = db.execute("SELECT name FROM recommendation_playlists WHERE id=?", (playlist_id,)).fetchone()
        if not playlist or db.execute("SELECT 1 FROM playlist_entries WHERE playlist_id=? LIMIT 1", (playlist_id,)).fetchone():
            return
        folder_name = safe_playlist_folder(playlist["name"])
    playlist_dir = pathlib.Path(NAVIDROME_PLAYLIST_PATH) if NAVIDROME_PLAYLIST_PATH else root
    output = playlist_dir / f"{folder_name}.m3u"
    with connect() as db:
        if db.execute("SELECT 1 FROM playlist_entries WHERE playlist_id=? LIMIT 1", (playlist_id,)).fetchone():
            return
        ordered = []
        # В «Загрузках» порядок обратный, и прежний M3U для них не нужен: файлы встают по времени.
        if output.is_file() and not is_downloads(playlist_id):
            try:
                prior_lines = output.read_text(encoding="utf-8-sig").splitlines()
                for index, line in enumerate(prior_lines):
                    value = line.strip()
                    if not value or value.startswith("#"):
                        continue
                    candidate = (root / pathlib.PurePosixPath(value)).resolve()
                    if candidate.is_relative_to(root) and candidate.is_file() and candidate.suffix.lower() in AUDIO_EXTS:
                        title = candidate.stem
                        for preceding in reversed(prior_lines[:index]):
                            if preceding.startswith("#EXTINF:"):
                                title = preceding.partition(",")[2].strip() or title
                                break
                        ordered.append((value.replace("\\", "/"), title, None))
            except (OSError, UnicodeError):
                ordered = []

        def saved_at(path):
            return (root / path).stat().st_mtime
        # Include older files that were not present in the previous M3U, in a stable order.
        folder = (root / folder_name).resolve()
        if folder.is_relative_to(root) and folder.is_dir():
            known = {path.casefold() for path, _, _ in ordered}
            extra = []
            for current, dirs, names in os.walk(folder):
                dirs.sort(key=str.casefold)
                for name in sorted(names, key=str.casefold):
                    candidate = (pathlib.Path(current) / name).resolve()
                    if candidate.suffix.lower() not in AUDIO_EXTS or not candidate.is_file() or not candidate.is_relative_to(root):
                        continue
                    relative = candidate.relative_to(root).as_posix()
                    if relative.casefold() not in known:
                        extra.append((relative, candidate.stem, None))
            if is_downloads(playlist_id):
                tracks = {row["local_path"]: row for row in db.execute("SELECT id,title,local_path FROM tracks WHERE local_path<>''")}
                extra = [(path, tracks[path]["title"], tracks[path]["id"]) if path in tracks else (path, title, None) for path, title, _ in extra]
                extra.sort(key=lambda entry: saved_at(entry[0]))
            ordered.extend(extra)
        for position, (path, title, track_id) in enumerate(ordered, start=1):
            db.execute("INSERT OR IGNORE INTO playlist_entries(playlist_id,position,path,title,track_id,created) VALUES(?,?,?,?,?,?)",
                       (playlist_id, position, path, title, track_id, saved_at(path) if is_downloads(playlist_id) else time.time()))


def _playlist_m3u_content(playlist_id):
    entries = _playlist_entries(playlist_id)
    lines = ["#EXTM3U"]
    for entry in entries:
        label = str(entry.get("title") or pathlib.PurePosixPath(entry["path"]).stem).replace("\r", " ").replace("\n", " ")
        lines.extend((f"#EXTINF:-1,{label}", str(entry["path"]).replace("\\", "/")))
    return "\n".join(lines) + "\n"


def _write_navidrome_playlist():
    """Write every recommendation M3U using the durable append order."""
    if not NAVIDROME_PLAYLIST_PATH:
        return False
    changed = False
    playlist_dir = pathlib.Path(NAVIDROME_PLAYLIST_PATH)
    playlist_dir.mkdir(parents=True, exist_ok=True)
    with connect() as db:
        playlists = db.execute("SELECT id,name FROM recommendation_playlists").fetchall()
    for playlist in playlists:
        output = playlist_dir / f"{safe_playlist_folder(playlist['name'])}.m3u"
        content = _playlist_m3u_content(playlist["id"])
        if output.exists() and output.read_text(encoding="utf-8-sig") == content:
            continue
        temporary = output.with_suffix(output.suffix + ".tmp")
        temporary.write_text(content, encoding="utf-8-sig", newline="\n")
        os.replace(temporary, output)
        changed = True
        log.info("Updated Navidrome playlist %s with %d tracks", playlist["id"], max(0, content.count("#EXTINF:")))
    legacy_output = playlist_dir / "Last.fm - Recent recommendations.m3u"
    if legacy_output.exists() and RECENT_PLAYLIST_NAME != legacy_output.stem:
        legacy_output.unlink(missing_ok=True)
        changed = True
    return changed


def sync_navidrome_playlist():
    with playlist_sync_lock:
        written = _write_navidrome_playlist()
    if written:
        navidrome.request_scan()


def hide_entries(ids, skipped=()):
    """Убрать записи из плейлиста, не забывая о них. skipped — те из них, что пролистали. Файлы остаются."""
    now = time.time()
    with playlist_sync_lock:
        with connect() as db:
            db.executemany("UPDATE playlist_entries SET removed_at=?,skipped_at=? WHERE id=?",
                           [(now, now if entry in skipped else None, entry) for entry in ids])
    sync_navidrome_playlist()


def start_request(run, at, about=None):
    """Освободить «Волну по запросу» для подбора run о about, начатого в at. Повторный вызов для того же подбора ничего не меняет.

    Прежние треки уходят из плейлиста, а те, что ещё не начали искаться, — и из очереди. Файлы остаются.
    """
    if run and settings()["wave_request_run"] == run:
        return
    # Прослушанное до начала волны к ней не относится, поэтому отсчёт идёт с at.
    save_settings({"wave_request_run": run or uuid.uuid4().hex, "wave_request_from": at,
                   "wave_request_last_heard": at})
    remember_request(about)
    _release(own_id(REQUEST_PLAYLIST_ID), at)


def start_over(run, at):
    """То же для «Моей волны», когда плеер просит начать её заново."""
    if settings()["wave_run"] == run:
        return
    save_settings({"wave_run": run, "wave_from": at})
    _release(own_id(WAVE_PLAYLIST_ID), at)


def begun_at(playlist_id):
    """С какого времени идёт нынешняя волна плейлиста: треки, заказанные раньше, в него уже не попадают."""
    key = {REQUEST_PLAYLIST_ID: "wave_request_from", WAVE_PLAYLIST_ID: "wave_from"}.get(split_playlist(playlist_id)[0])
    if not key:
        return 0
    with as_person(split_playlist(playlist_id)[1]):
        return float(settings()[key])


def _release(playlist_id, at):
    """Убрать из плейлиста всё прежнее, а из очереди — то, что ещё не начали искать."""
    entries = _playlist_entries(playlist_id)
    waiting = sql_list(status for status in STATUS_GROUPS["waiting"] if status != "claimed")
    with state.lock, connect() as db:
        db.execute(f"DELETE FROM tracks WHERE playlist_id=? AND created<? AND status IN {waiting}", (playlist_id, at))
    if entries:
        hide_entries([entry["id"] for entry in entries])


def remember_request(about):
    save_settings({"wave_request_about": json.dumps(about, ensure_ascii=False) if about else ""})


def request_wave():
    """(номер, о чём) текущей «Волны по запросу»; о чём — None, если волны нет или она начата до версии 0.0.24."""
    saved = settings()
    try:
        about = json.loads(saved["wave_request_about"] or "null")
    except ValueError:
        about = None
    return saved["wave_request_run"], about


def request_heard(limit):
    """Недавно прослушанные треки текущей «Волны по запросу», последние сверху, и те, что уже ушли из плейлиста: (исполнитель, название)."""
    with connect() as db:
        rows = db.execute("""SELECT title FROM playlist_entries WHERE playlist_id=:playlist AND created>=:at AND heard_at>=:at
            ORDER BY heard_at DESC LIMIT :limit""",
                          {"playlist": own_id(REQUEST_PLAYLIST_ID), "at": float(settings()["wave_request_from"]), "limit": limit}).fetchall()
    parts = [re.split(r"\s+[-–—]\s+", row["title"], maxsplit=1) for row in rows]
    return [tuple(part) for part in parts if len(part) == 2]


def downloads_folder(person_id=""):
    """Папка отдельных загрузок человека. Их плейлист появляется с первой из них и забирает то, что уже лежит в папке."""
    playlist_id = personal_id(DOWNLOADS_PLAYLIST_ID, person_id)
    with connect() as db:
        playlist = db.execute("SELECT name FROM recommendation_playlists WHERE id=?", (playlist_id,)).fetchone()
    if playlist:
        return safe_playlist_folder(playlist["name"])
    with as_person(person_id):
        name = unique_playlist_name(own_name(DOWNLOADS_PLAYLIST_NAME), playlist_id)
    with connect() as db:
        db.execute("INSERT OR IGNORE INTO recommendation_playlists(id,name,category,updated) VALUES(?,?,?,?)",
                   (playlist_id, name, DOWNLOADS_PLAYLIST_ID, time.time()))
    _seed_playlist_entries(playlist_id)
    return safe_playlist_folder(name)


def append_navidrome_playlist_entry(track, local_path):
    path = pathlib.PurePosixPath(local_path)
    normalized_path = path.as_posix()
    try:
        with playlist_sync_lock:
            playlist_id = track["playlist_id"] or (None if track["recommendation_id"] else DOWNLOADS_PLAYLIST_ID)
            if not playlist_id:
                with connect() as db:
                    row = db.execute("SELECT playlist_id FROM recommendation_items WHERE id=?", (track["recommendation_id"],)).fetchone()
                playlist_id = row["playlist_id"] if row else RECENT_PLAYLIST_ID
            with connect() as db:
                playlist = db.execute("SELECT name FROM recommendation_playlists WHERE id=?", (playlist_id,)).fetchone()
            if not playlist:
                return False
            folder_name = safe_playlist_folder(playlist["name"])
            if not path.parts or path.parts[0] != folder_name:
                return False
            _seed_playlist_entries(playlist_id)
            root = pathlib.Path(DOWNLOAD_DESTINATION_PATH or NAVIDROME_MUSIC_PATH or ".").resolve()
            candidate = (root / path).resolve()
            if not candidate.is_relative_to(root) or not candidate.is_file():
                return False
            if track["created"] < begun_at(playlist_id):
                # Докачался трек прежней волны: запоминаем его, но в новую не добавляем.
                with connect() as db:
                    db.execute("""INSERT OR IGNORE INTO playlist_entries(playlist_id,position,path,title,track_id,created,removed_at)
                        VALUES(?,0,?,?,?,?,?)""", (playlist_id, normalized_path, track["title"], track["id"], time.time(), time.time()))
                return False
            with connect() as db:
                exists = db.execute("SELECT removed_at,track_id FROM playlist_entries WHERE playlist_id=? AND path=?", (playlist_id, normalized_path)).fetchone()
                position = db.execute("SELECT COALESCE(MAX(position),0)+1 FROM playlist_entries WHERE playlist_id=?", (playlist_id,)).fetchone()[0]
                if exists and exists["removed_at"] and exists["track_id"] != track["id"]:
                    # Убранный после прослушивания трек скачан заново: он снова новый и встаёт в конец.
                    db.execute("""UPDATE playlist_entries SET position=?,title=?,track_id=?,created=?,fresh_from=?,heard_at=NULL,removed_at=NULL,skipped_at=NULL
                        WHERE playlist_id=? AND path=?""",
                               (position, track["title"], track["id"], time.time(), time.time(), playlist_id, normalized_path))
                elif not exists:
                    db.execute("INSERT INTO playlist_entries(playlist_id,position,path,title,track_id,created) VALUES(?,?,?,?,?,?)",
                               (playlist_id, position, normalized_path, track["title"], track["id"], time.time()))
                else:
                    db.execute("UPDATE playlist_entries SET title=?,track_id=COALESCE(track_id,?) WHERE playlist_id=? AND path=?",
                               (track["title"], track["id"], playlist_id, normalized_path))
            playlist_changed = False
            if NAVIDROME_PLAYLIST_PATH:
                playlist_dir = pathlib.Path(NAVIDROME_PLAYLIST_PATH)
                playlist_dir.mkdir(parents=True, exist_ok=True)
                output = playlist_dir / f"{folder_name}.m3u"
                content = _playlist_m3u_content(playlist_id)
                if not output.exists() or output.read_text(encoding="utf-8-sig") != content:
                    temporary = output.with_suffix(output.suffix + ".tmp")
                    temporary.write_text(content, encoding="utf-8-sig", newline="\n")
                    os.replace(temporary, output)
                    playlist_changed = True
    except OSError as exc:
        log.warning("Could not add file to Navidrome playlist: %s", exc)
        return False
    if playlist_changed:
        log.info("Added downloaded file to Navidrome playlist: %s", normalized_path)
    if playlist_changed:
        navidrome.request_scan()
    return True


def playlist_payload(playlist_id):
    with connect() as db:
        playlist = db.execute("SELECT * FROM recommendation_playlists WHERE id=?", (playlist_id,)).fetchone()
        if not playlist:
            return None
        rows = db.execute("""SELECT ri.*,t.status AS download_status,t.download_state,
            t.result AS download_result,t.local_path AS track_local_path
            FROM recommendation_items ri LEFT JOIN tracks t ON t.id=ri.track_id
            WHERE ri.playlist_id=? ORDER BY ri.position""", (playlist_id,)).fetchall()
    recommendations = []
    for row in rows:
        item = dict(row)
        item["downloaded_path"] = library_file(item.get("track_local_path")) or library_file(item.get("local_path"))
        item["available"] = bool(item["downloaded_path"])
        item["state"] = "available" if item["available"] else item.get("download_status") or "recommended"
        recommendations.append(item)
    return {
        "id": playlist["id"], "name": playlist["name"], "category": playlist["category"],
        "updated_at": playlist["updated"], "items": recommendations,
        "downloaded_items": _playlist_entries(playlist_id),
    }


def list_playlists():
    with connect() as db:
        playlists = db.execute("""SELECT p.*,(SELECT COUNT(*) FROM recommendation_items ri WHERE ri.playlist_id=p.id)
            AS recommendation_count FROM recommendation_playlists p ORDER BY name COLLATE NOCASE""").fetchall()
    return [dict(playlist, downloaded_count=len(_playlist_entries(playlist["id"]))) for playlist in playlists]


def delete_playlist(playlist_id):
    """Удалить плейлист и его M3U. Скачанные аудиофайлы и записи очереди остаются."""
    with playlist_sync_lock:
        with connect() as db:
            playlist = db.execute("SELECT name FROM recommendation_playlists WHERE id=?", (playlist_id,)).fetchone()
            if not playlist:
                return False
            # Недокачанное попадёт в «Загрузки» того же человека.
            owner = split_playlist(playlist_id)[1]
            db.execute("UPDATE tracks SET playlist_id=?,recommendation_id=NULL WHERE playlist_id=?",
                       (personal_id(DOWNLOADS_PLAYLIST_ID, owner) if owner else None, playlist_id))
            db.execute("DELETE FROM playlist_entries WHERE playlist_id=?", (playlist_id,))
            db.execute("DELETE FROM recommendation_items WHERE playlist_id=?", (playlist_id,))
            db.execute("DELETE FROM recommendation_playlists WHERE id=?", (playlist_id,))
        if NAVIDROME_PLAYLIST_PATH:
            output = pathlib.Path(NAVIDROME_PLAYLIST_PATH) / f"{safe_playlist_folder(playlist['name'])}.m3u"
            try:
                output.unlink(missing_ok=True)
            except OSError as exc:
                log.warning("Could not delete playlist file %s: %s", output, exc)
    navidrome.request_scan()
    return True
