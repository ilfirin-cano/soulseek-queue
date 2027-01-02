"""SQLite: схема, миграции, настройки и запись состояния треков."""
import contextlib
import contextvars
import json
import os
import sqlite3
import time

from . import config
from .config import DEFAULTS, LASTING, PERSONAL_SETTINGS, REQUEST_PLAYLIST_ID, RUNNING_SEARCHES, personal_id, sql_list

SCHEMA_VERSION = 4
# Для кого сейчас идёт работа: номер человека, у владельца сервиса он пустой. Новый поток начинает с владельца.
person = contextvars.ContextVar("person", default="")


@contextlib.contextmanager
def as_person(person_id):
    token = person.set(person_id)
    try:
        yield
    finally:
        person.reset(token)


def connect():
    os.makedirs(os.path.dirname(config.DB_PATH) or ".", exist_ok=True)
    db = sqlite3.connect(config.DB_PATH, timeout=20)
    db.row_factory = sqlite3.Row
    return db


ADDED_COLUMNS = {
    "first_pass_seconds": "REAL",
    "search_seconds_total": "REAL NOT NULL DEFAULT 0",
    "search_started_at": "REAL",
    "batch_id": "TEXT",
    "download_enabled": "INTEGER NOT NULL DEFAULT 1",
    "download_id": "TEXT",
    "download_requested_at": "REAL",
    "download_state": "TEXT",
    "filesize": "INTEGER NOT NULL DEFAULT 0",
    "recommendation_id": "TEXT",
    "local_path": "TEXT",
    "move_attempts": "INTEGER NOT NULL DEFAULT 0",
    "download_state_since": "REAL",
    "download_attempted_sources": "TEXT NOT NULL DEFAULT '[]'",
    "download_retry_count": "INTEGER NOT NULL DEFAULT 0",
    "playlist_id": "TEXT",
    "download_percent": "REAL",
    "bitrate": "INTEGER",
    "candidates": "TEXT NOT NULL DEFAULT '[]'",
    "race": "TEXT",
}


def init_db():
    with connect() as db:
        db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.execute("""CREATE TABLE IF NOT EXISTS tracks (
            id TEXT PRIMARY KEY, title TEXT NOT NULL, query TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'queued', pass INTEGER NOT NULL DEFAULT 1,
            search_id TEXT, result TEXT, username TEXT, filename TEXT, error TEXT,
            created REAL NOT NULL, updated REAL NOT NULL,
            first_pass_seconds REAL, search_seconds_total REAL NOT NULL DEFAULT 0,
            search_started_at REAL, batch_id TEXT, download_enabled INTEGER NOT NULL DEFAULT 1,
            download_id TEXT, download_requested_at REAL, download_state TEXT,
            filesize INTEGER NOT NULL DEFAULT 0, local_path TEXT,
            move_attempts INTEGER NOT NULL DEFAULT 0,
            download_state_since REAL,
            download_attempted_sources TEXT NOT NULL DEFAULT '[]',
            download_retry_count INTEGER NOT NULL DEFAULT 0,
            playlist_id TEXT)""")
        db.execute("""CREATE TABLE IF NOT EXISTS recommendation_playlists (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL,
            updated REAL NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS recommendation_items (
            id TEXT PRIMARY KEY, playlist_id TEXT NOT NULL, artist TEXT NOT NULL,
            title TEXT NOT NULL, match REAL, source TEXT, url TEXT, position INTEGER NOT NULL,
            track_id TEXT, local_path TEXT, created REAL NOT NULL,
            FOREIGN KEY(playlist_id) REFERENCES recommendation_playlists(id),
            FOREIGN KEY(track_id) REFERENCES tracks(id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS playlist_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            playlist_id TEXT NOT NULL, position INTEGER NOT NULL,
            path TEXT NOT NULL, title TEXT NOT NULL, track_id TEXT,
            created REAL NOT NULL, UNIQUE(playlist_id,path),
            FOREIGN KEY(playlist_id) REFERENCES recommendation_playlists(id),
            FOREIGN KEY(track_id) REFERENCES tracks(id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS wave_history (
            key TEXT PRIMARY KEY, artist TEXT NOT NULL, title TEXT NOT NULL,
            plays INTEGER NOT NULL, last_played REAL NOT NULL)""")
        _init_shown(db)
        db.execute("""CREATE TABLE IF NOT EXISTS waves (
            playlist_id TEXT PRIMARY KEY, run TEXT NOT NULL, begun REAL NOT NULL, heard REAL NOT NULL, about TEXT NOT NULL DEFAULT '')""")
        # Остальные пользователи. Владелец сервиса здесь не записан: его вход и ключ лежат в настройках.
        db.execute("""CREATE TABLE IF NOT EXISTS people (
            id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE, password TEXT NOT NULL,
            key_hash TEXT NOT NULL UNIQUE, navidrome_id TEXT, created REAL NOT NULL)""")
        existing = {row["name"] for row in db.execute("PRAGMA table_info(tracks)")}
        for name, definition in ADDED_COLUMNS.items():
            if name not in existing:
                db.execute(f"ALTER TABLE tracks ADD COLUMN {name} {definition}")
        # Прослушанное не удаляется, а помечается: по записям «Волна» знает, что трек уже был, а плейлист
        # без единой записи собрался бы заново из файлов папки. fresh_from — с какого времени трек снова новый.
        existing = {row["name"] for row in db.execute("PRAGMA table_info(playlist_entries)")}
        for name, definition in (("heard_at", "REAL"), ("removed_at", "REAL"), ("fresh_from", "REAL NOT NULL DEFAULT 0"),
                                 ("skipped_at", "REAL"), ("navidrome_id", "TEXT")):
            if name not in existing:
                db.execute(f"ALTER TABLE playlist_entries ADD COLUMN {name} {definition}")
        # Рекомендация не должна ссылаться на удалённую запись очереди: иначе её нельзя добавить снова.
        db.execute("""CREATE TRIGGER IF NOT EXISTS tracks_unlink AFTER DELETE ON tracks BEGIN
            UPDATE recommendation_items SET track_id=NULL WHERE track_id=OLD.id;
            UPDATE playlist_entries SET track_id=NULL WHERE track_id=OLD.id;
            END""")
        _init_wave_log(db)
        _init_wave_portions(db)
        for key, value in {**DEFAULTS, "paused": "false"}.items():
            db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES (?,?)", (key, str(value)))
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version < 1:
            _migrate_to_1(db)
        if version == 1:
            # Выпуск 0.06 заменил ожидание пира с 5 на 600 секунд; возвращаем прежнее значение.
            db.execute("UPDATE settings SET value='5' WHERE key='download_stall_seconds' AND value='600'")
        # До версии 4 хранилось число песен из десяти отправных точек, теперь — проценты.
        db.execute("""UPDATE settings SET value=(SELECT CAST(MAX(0,MIN(10,CAST(value AS INTEGER)))*10 AS TEXT)
            FROM settings WHERE key='wave_history_seeds')
            WHERE key='wave_history_share' AND EXISTS(SELECT 1 FROM settings WHERE key='wave_history_seeds')""")
        db.execute("DELETE FROM settings WHERE key='wave_history_seeds'")
        _split_requests(db)
        if version in (1, 2):
            _restore_first_wave(db)
        if version < SCHEMA_VERSION:
            db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        _recover_interrupted(db)


def _init_shown(db):
    """Показанное в подборах, у каждого человека своё."""
    existing = {row["name"] for row in db.execute("PRAGMA table_info(wave_shown)")}
    if existing and "person" not in existing:
        db.execute("ALTER TABLE wave_shown RENAME TO wave_shown_old")
    db.execute("""CREATE TABLE IF NOT EXISTS wave_shown (
        key TEXT NOT NULL, shown REAL NOT NULL, artist TEXT, title TEXT, person TEXT NOT NULL DEFAULT '', PRIMARY KEY(person,key))""")
    if existing and "person" not in existing:
        # До версии 0.0.30 показанное хранилось без названий.
        names = "artist,title" if "artist" in existing else "NULL,NULL"
        db.execute(f"INSERT INTO wave_shown(key,shown,artist,title) SELECT key,shown,{names} FROM wave_shown_old")
        db.execute("DROP TABLE wave_shown_old")


def _split_requests(db):
    """До версии 0.0.37 все волны по запросу делили один плейлист. Последняя остаётся со своими треками и занимает первое место."""
    saved = {row["key"]: row["value"] for row in db.execute("SELECT key,value FROM settings WHERE key GLOB 'wave_request_*'")}
    for key, run in saved.items():
        name, _, owner = key.partition("-")
        if name != "wave_request_run" or not run:
            continue
        begun, heard, about = (saved.get(personal_id(f"wave_request_{part}", owner)) for part in ("from", "last_heard", "about"))
        place = personal_id(REQUEST_PLAYLIST_ID, owner)
        try:
            kind = (json.loads(about or "null") or {}).get("kind")
        except (ValueError, AttributeError):
            kind = about = None
        if kind in LASTING:
            # У этой волны теперь свой постоянный плейлист.
            lasting = personal_id(LASTING[kind][0], owner)
            for table, column in (("recommendation_playlists", "id"), ("recommendation_items", "playlist_id"),
                                  ("playlist_entries", "playlist_id"), ("tracks", "playlist_id")):
                db.execute(f"UPDATE {table} SET {column}=? WHERE {column}=?", (lasting, place))
            place = lasting
        db.execute("INSERT OR IGNORE INTO waves(playlist_id,run,begun,heard,about) VALUES(?,?,?,?,?)",
                   (place, run, float(begun or 0), float(heard or 0), about or ""))
    db.execute("DELETE FROM settings WHERE key GLOB 'wave_request_*'")


def _init_wave_log(db):
    """Лог подбора, поиска и скачивания. Ход каждого трека, откуда бы он ни взялся, записывают триггеры: так не теряется ни один переход."""
    db.execute("""CREATE TABLE IF NOT EXISTS wave_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, status TEXT, track TEXT, text TEXT NOT NULL)""")
    now = "(julianday('now')-2440587.5)*86400"
    for name in ("added", "changed", "deleted"):
        db.execute(f"DROP TRIGGER IF EXISTS wave_log_{name}")  # В прежних версиях триггеры знали только треки волн.
    db.execute(f"""CREATE TRIGGER wave_log_added AFTER INSERT ON tracks BEGIN
        INSERT INTO wave_log(at,status,track,text) VALUES({now},NEW.status,NEW.title,
            CASE WHEN NEW.download_enabled THEN 'Добавлено в очередь: найти и скачать' ELSE 'Добавлено в очередь: только найти' END);
        END""")
    db.execute(f"""CREATE TRIGGER wave_log_changed AFTER UPDATE OF status,result,error,filename ON tracks
        WHEN NEW.status IS NOT OLD.status OR NEW.result IS NOT OLD.result
            OR (NEW.error IS NOT OLD.error AND NEW.error IS NOT NULL) BEGIN
        INSERT INTO wave_log(at,status,track,text) VALUES({now},NEW.status,NEW.title,
            CASE WHEN NEW.result IS NOT OLD.result THEN COALESCE(NEW.result,'') ELSE '' END
            || CASE WHEN NEW.error IS NOT OLD.error AND NEW.error IS NOT NULL AND INSTR(COALESCE(NEW.result,''),NEW.error)=0
                THEN ' · ошибка: ' || NEW.error ELSE '' END
            || CASE WHEN NEW.filename IS NOT NULL AND (NEW.filename IS NOT OLD.filename OR NEW.username IS NOT OLD.username)
                THEN ' · файл у ' || COALESCE(NEW.username,'?') || ': ' || NEW.filename ELSE '' END
            || CASE WHEN NEW.race IS NOT NULL AND OLD.race IS NULL
                THEN ' · одновременно у ' || json_extract(NEW.race,'$.username') || ': ' || json_extract(NEW.race,'$.filename') ELSE '' END);
        END""")
    db.execute(f"""CREATE TRIGGER wave_log_deleted AFTER DELETE ON tracks BEGIN
        INSERT INTO wave_log(at,status,track,text) VALUES({now},OLD.status,OLD.title,'Удалено из очереди');
        END""")


def _init_wave_portions(db):
    """Порции «Волны» для плеера. Путь к файлу записывает триггер: он остаётся и после очистки очереди."""
    db.execute("""CREATE TABLE IF NOT EXISTS wave_portions (
        id TEXT PRIMARY KEY, created REAL NOT NULL, finished REAL, error TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS wave_portion_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT, portion_id TEXT NOT NULL,
        artist TEXT NOT NULL, title TEXT NOT NULL, source TEXT NOT NULL,
        track_id TEXT, path TEXT, file_at REAL, navidrome_id TEXT)""")
    # gone — трек прослушан или пролистан и ушёл из плейлиста волны.
    # library_path — песня библиотеки, которую не нужно скачивать; path у неё появляется, когда она встала в плейлист library_playlist.
    existing = {row["name"] for row in db.execute("PRAGMA table_info(wave_portion_items)")}
    for name, definition in (("gone", "INTEGER NOT NULL DEFAULT 0"), ("library_path", "TEXT"), ("library_playlist", "TEXT")):
        if name not in existing:
            db.execute(f"ALTER TABLE wave_portion_items ADD COLUMN {name} {definition}")
    db.execute("""CREATE TABLE IF NOT EXISTS wave_requests (
        id TEXT PRIMARY KEY, portion_id TEXT NOT NULL, at REAL NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS wave_portion_items_portion ON wave_portion_items(portion_id)")
    db.execute("CREATE INDEX IF NOT EXISTS wave_portion_items_track ON wave_portion_items(track_id)")
    db.execute("""CREATE TRIGGER IF NOT EXISTS wave_portion_file AFTER UPDATE OF local_path ON tracks
        WHEN COALESCE(NEW.local_path,'')<>'' AND NEW.local_path IS NOT OLD.local_path BEGIN
        UPDATE wave_portion_items SET path=NEW.local_path,file_at=(julianday('now')-2440587.5)*86400,navidrome_id=NULL
            WHERE track_id=NEW.id;
        END""")
    db.execute("UPDATE wave_portions SET finished=?,error='Подбор прерван перезапуском приложения' WHERE finished IS NULL", (time.time(),))


def _migrate_to_1(db):
    """Одноразовый перевод базы версий до 0.06."""
    db.execute("""UPDATE tracks SET playlist_id=(SELECT playlist_id FROM recommendation_items ri
        WHERE ri.id=tracks.recommendation_id) WHERE playlist_id IS NULL AND recommendation_id IS NOT NULL""")
    db.execute("UPDATE tracks SET batch_id=CAST(created AS TEXT) WHERE batch_id IS NULL")
    # Старые выпуски при каждом запуске возвращали скачанные треки в ожидание.
    db.execute("""UPDATE tracks SET status='downloaded' WHERE status='download_queued'
        AND (COALESCE(local_path,'')<>'' OR download_state LIKE '%Completed%Succeeded%')""")
    # Самые первые выпуски называли «downloaded» файл, лишь принятый в очередь slskd.
    db.execute("""UPDATE tracks SET status='download_queued',
        download_requested_at=COALESCE(download_requested_at,updated)
        WHERE status='downloaded' AND download_state IS NULL AND COALESCE(local_path,'')=''""")
    db.execute("""UPDATE recommendation_items SET track_id=NULL
        WHERE track_id IS NOT NULL AND track_id NOT IN (SELECT id FROM tracks)""")


def _restore_first_wave(db):
    """Вернуть «Волну» к условиям выпуска 0.08: подбор по списку исполнителей, без памяти о показанном."""
    db.execute("DROP TABLE IF EXISTS wave_cache")
    db.execute("DELETE FROM wave_shown")
    imported = db.execute("SELECT COUNT(*) FROM wave_history").fetchone()[0]
    if not imported and not (config.NAVIDROME_URL and config.NAVIDROME_USERNAME and config.NAVIDROME_PASSWORD):
        db.execute("UPDATE settings SET value='0' WHERE key='wave_history_share' AND value='60'")


def _recover_interrupted(db):
    """Вернуть в очередь работу, прерванную остановкой контейнера."""
    # updated — последнее известное время: простой контейнера во время поиска не засчитывается.
    db.execute(f"""UPDATE tracks SET
        search_seconds_total=search_seconds_total+MAX(0,updated-COALESCE(search_started_at,updated)),
        search_started_at=NULL, search_id=NULL,
        status=CASE WHEN pass=2 THEN 'retry_queued' WHEN pass=3 THEN 'sequential_queued' ELSE 'queued' END
        WHERE status IN {sql_list(RUNNING_SEARCHES)}""")
    # Файл выбран, но процесс остановился до передачи в slskd: монитор загрузок передаст его.
    db.execute("""UPDATE tracks SET status='download_queuing' WHERE status='found' AND download_enabled=1
        AND username IS NOT NULL AND filename IS NOT NULL""")


def settings():
    with connect() as db:
        result = {r["key"]: r["value"] for r in db.execute("SELECT key,value FROM settings")}
    if person.get():
        for key in PERSONAL_SETTINGS:
            result[key] = result.get(personal_id(key, person.get()), str(DEFAULTS[key]))
    for key in ("search_seconds", "retry_seconds", "concurrency", "match_threshold", "retry_match_threshold",
                "download_stall_seconds", "download_max_retries"):
        result[key] = int(result[key])
    result["download_stall_seconds"] = max(1, min(config.MAX_STALL_SECONDS, result["download_stall_seconds"]))
    result["download_max_retries"] = max(1, min(5, result["download_max_retries"]))
    for key in ("retry_enabled", "burst_searches", "fast_search", "prefer_mp3", "paused"):
        result[key] = result[key].lower() == "true"
    return result


def save_settings(values):
    with connect() as db:
        db.executemany("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       [(personal_id(key, person.get()) if key in PERSONAL_SETTINGS else key, str(value)) for key, value in values.items()])


def get_track(track_id):
    with connect() as db:
        return db.execute("SELECT * FROM tracks WHERE id=?", (track_id,)).fetchone()


def update_track(track_id, only_status=None, only_source=None, **values):
    """Записать поля трека; вернуть False, если трек удалён или уже изменён.

    only_status и only_source (username, filename) защищают действия пользователя
    от фонового потока, который работает со старым снимком записи.
    """
    values["updated"] = time.time()
    where, args = "id=?", [track_id]
    if only_status:
        where += f" AND status IN ({','.join('?' for _ in only_status)})"
        args += only_status
    if only_source:
        where += " AND username IS ? AND filename IS ?"
        args += only_source
    with connect() as db:
        cursor = db.execute("UPDATE tracks SET " + ",".join(f"{key}=?" for key in values) + " WHERE " + where,
                            [*values.values(), *args])
        return cursor.rowcount > 0
