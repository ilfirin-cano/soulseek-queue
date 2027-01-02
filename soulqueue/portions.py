"""Порции «Волны» для плеера: что подобрано, что уже скачано и под каким номером это лежит в Navidrome.

Порция хранится в базе отдельно от плейлиста и очереди: плейлист помнит только последний подбор,
а записи очереди пользователь может очистить.
"""
import logging
import threading
import time

from . import navidrome, state
from .config import DOWNLOADS_PLAYLIST_ID, MAX_MOVE_ATTEMPTS, STATUS_GROUPS, WAVE_PLAYLIST_ID, sql_any
from .db import connect
from .playlists import library_file

log = logging.getLogger("soulqueue")
KEEP = 200                # столько последних порций хранится
INDEX_SECONDS = 600       # дольше этого плеер не ждёт, пока Navidrome увидит готовый файл
LOOKUP_SECONDS, LOOKUP_PAUSE = 3, 15   # как часто спрашивать Navidrome о новых файлах: обычно и после ошибки
REQUEST_SECONDS = 2 * 86400  # столько помнятся номера заказов
PENDING = ("waiting", "searching", "downloading", "indexing")
STATES = {status: group for group, statuses in STATUS_GROUPS.items() for status in statuses}

lookup_lock, lookup = threading.Lock(), {"next": 0.0, "error": None}


def begin(portion_id):
    with connect() as db:
        db.execute("DELETE FROM wave_portion_items WHERE portion_id=?", (portion_id,))
        db.execute("INSERT OR REPLACE INTO wave_portions(id,created) VALUES(?,?)", (portion_id, time.time()))
        # Сохранённую волну по запросу могут продолжить и спустя много других порций, поэтому её порция не удаляется.
        # Список отдельных загрузок хранится так же и не удаляется никогда.
        old = f"""(SELECT id FROM wave_portions WHERE NOT {sql_any("id", DOWNLOADS_PLAYLIST_ID)}
                AND id NOT IN (SELECT run FROM waves)
            ORDER BY created DESC,rowid DESC LIMIT -1 OFFSET ?)"""
        db.execute(f"DELETE FROM wave_portion_items WHERE portion_id IN {old}", (KEEP,))
        db.execute(f"DELETE FROM wave_portions WHERE id IN {old}", (KEEP,))


def reopen(portion_id):
    """Продолжить порцию: продолжение волны по запросу дописывается в ту же порцию, за которой уже следит плеер."""
    with connect() as db:
        db.execute("INSERT OR IGNORE INTO wave_portions(id,created) VALUES(?,?)", (portion_id, time.time()))
        db.execute("UPDATE wave_portions SET finished=NULL,error=NULL WHERE id=?", (portion_id,))


def hide(portion_id, paths):
    """Больше не показывать в порции треки, ушедшие из плейлиста."""
    with connect() as db:
        db.executemany("UPDATE wave_portion_items SET gone=1 WHERE portion_id=? AND path=?",
                       [(portion_id, path) for path in paths])


def add(portion_id, items):
    """Запомнить треки, уже поставленные в очередь. items — рекомендации с номерами из плейлиста."""
    now = time.time()
    with connect() as db:
        for item in items:
            # Трек мог остаться от прошлого подбора вместе с файлом: тогда новой записи в очереди нет.
            known = db.execute("""SELECT ri.track_id,COALESCE(NULLIF(t.local_path,''),ri.local_path) AS path
                FROM recommendation_items ri LEFT JOIN tracks t ON t.id=ri.track_id WHERE ri.id=?""", (item["id"],)).fetchone()
            path = known["path"] if known else None
            if item.get("library_path"):
                # Песня библиотеки ждёт своего места в плейлисте: его выбирает library.release.
                db.execute("""INSERT INTO wave_portion_items(portion_id,artist,title,source,file_at,navidrome_id,library_path,library_playlist)
                    VALUES(?,?,?,?,?,?,?,(SELECT playlist_id FROM recommendation_items WHERE id=?))""",
                           (portion_id, item["artist"], item["title"], item.get("source") or "", now, item["navidrome_id"],
                            item["library_path"], item["id"]))
                continue
            db.execute("""INSERT INTO wave_portion_items(portion_id,artist,title,source,track_id,path,file_at)
                VALUES(?,?,?,?,?,?,?)""", (portion_id, item["artist"], item["title"], item.get("source") or "",
                                           known["track_id"] if known else None, path, now if path else None))


def add_track(portion_id, artist, title, track_id):
    """Дописать один трек, у которого нет рекомендации. Порция при этом считается законченной: подбора в ней не бывает."""
    now = time.time()
    with connect() as db:
        db.execute("INSERT OR IGNORE INTO wave_portions(id,created,finished) VALUES(?,?,?)", (portion_id, now, now))
        # Трек мог скачаться раньше, чем эта строка записана: тогда триггер пути уже сработал.
        known = db.execute("SELECT NULLIF(local_path,'') AS path FROM tracks WHERE id=?", (track_id,)).fetchone()
        path = known["path"] if known else None
        db.execute("INSERT INTO wave_portion_items(portion_id,artist,title,source,track_id,path,file_at) VALUES(?,?,?,'',?,?,?)",
                   (portion_id, artist, title, track_id, path, now if path else None))


def known(portion_ids):
    """Какие из этих порций есть в базе."""
    with connect() as db:
        every = {row[0] for row in db.execute("SELECT id FROM wave_portions")}
    return every.intersection(portion_ids)


def finish(portion_id, error=None):
    with connect() as db:
        db.execute("UPDATE wave_portions SET finished=?,error=? WHERE id=?", (time.time(), error, portion_id))


def unreachable(portion_id):
    """Подбор закончился ничем, потому что источники не ответили."""
    with connect() as db:
        return bool(db.execute("""SELECT 1 FROM wave_portions p WHERE id=? AND error IS NOT NULL
            AND NOT EXISTS(SELECT 1 FROM wave_portion_items i WHERE i.portion_id=p.id)""", (portion_id,)).fetchone())


order_lock = threading.Lock()


def once(request_id, place):
    """Выполнить заказ place() один раз: повтор с тем же номером получает прежний ответ (номер порции, новый ли подбор).

    Номер присылает плеер: при плохой связи ответ мог потеряться, хотя заказ уже принят.
    """
    if not request_id:
        return place()
    with order_lock:
        with connect() as db:
            known = db.execute("SELECT portion_id FROM wave_requests WHERE id=?", (request_id,)).fetchone()
        if known:
            return known["portion_id"], True
        portion_id, started = place()
        # Запоминается только начатый подбор: ответ «пока не нужно» позже может оказаться другим.
        if started:
            with connect() as db:
                db.execute("INSERT INTO wave_requests(id,portion_id,at) VALUES(?,?,?)",
                           (request_id, portion_id, time.time()))
                db.execute("DELETE FROM wave_requests WHERE at<?", (time.time() - REQUEST_SECONDS,))
        return portion_id, started


def _state(row, now):
    """Состояние трека для плеера и причина, если он не будет готов."""
    if row["path"] and library_file(row["path"]):
        if row["navidrome_id"]:
            return "ready", None
        if now - (row["file_at"] or now) > INDEX_SECONDS:
            return "failed", "Файл скачан, но Navidrome его не видит"
        return "indexing", None
    if row["library_path"] and not row["path"]:
        return "waiting", None
    if not row["status"]:
        return "removed", "Файл удалён" if row["path"] else "Удалён из очереди"
    if row["status"] == "downloaded":
        if row["path"]:
            return "removed", "Файл удалён"
        if row["move_attempts"] >= MAX_MOVE_ATTEMPTS:
            return "failed", row["result"]
        return "downloading", None  # Файл ещё переносится в библиотеку.
    if row["status"] == "found" and row["download_enabled"]:
        return "waiting", None  # Найден, но скачивание придержано ради первых треков волны.
    group = STATES.get(row["status"], "waiting")
    return group, row["error"] or row["result"] if group in ("failed", "not_found") else None


def _find_in_navidrome(rows):
    """Узнать номера песен для готовых файлов. Вернуть {номер строки: номер песни}."""
    if not navidrome.configured():
        lookup["error"] = "Navidrome не подключён"
        return {}
    if not lookup_lock.acquire(blocking=False):
        return {}
    try:
        if time.time() < lookup["next"]:
            return {}
        try:
            found = navidrome.songs_by_path({row["path"]: row["title"] for row in rows})
            lookup.update(next=time.time() + LOOKUP_SECONDS, error=None)
        except RuntimeError as exc:
            log.warning("Could not find new songs in Navidrome: %s", exc)
            lookup.update(next=time.time() + LOOKUP_PAUSE, error=str(exc))
            return {}
    finally:
        lookup_lock.release()
    found = {row["id"]: found[row["path"]] for row in rows if row["path"] in found}
    with connect() as db:
        db.executemany("UPDATE wave_portion_items SET navidrome_id=? WHERE id=?", [(song, item) for item, song in found.items()])
    return found


def payload(portion_id):
    with connect() as db:
        portion = db.execute("SELECT * FROM wave_portions WHERE id=?", (portion_id,)).fetchone()
        rows = [dict(row) for row in db.execute("""SELECT p.*,t.status,t.result,t.error,t.download_percent,t.move_attempts,t.download_enabled
            FROM wave_portion_items p LEFT JOIN tracks t ON t.id=p.track_id WHERE p.portion_id=? ORDER BY p.id""", (portion_id,))]
    if not portion:
        return None
    missing = [row for row in rows if row["path"] and not row["navidrome_id"] and not row["gone"] and library_file(row["path"])]
    found = _find_in_navidrome(missing) if missing else {}
    with connect() as db:
        # Один и тот же файл бывает в нескольких волнах, поэтому место берётся из плейлиста этой.
        entries = {row["path"]: row for row in db.execute(f"""SELECT path,position,MAX(created,COALESCE(fresh_from,0)) AS added
            FROM playlist_entries WHERE removed_at IS NULL AND (playlist_id=(SELECT playlist_id FROM waves WHERE run=:run)
                OR {sql_any("playlist_id", WAVE_PLAYLIST_ID)} AND NOT EXISTS(SELECT 1 FROM waves WHERE run=:run))""", {"run": portion_id})}
    now, items = time.time(), []
    for position, row in enumerate(rows, start=1):
        if row["gone"]:
            continue
        row["navidrome_id"] = found.get(row["id"], row["navidrome_id"])
        status, reason = _state(row, now)
        entry = entries.get(row["path"]) if status == "ready" else None
        items.append({"position": position, "artist": row["artist"], "title": row["title"], "source": row["source"], "state": status,
                      "percent": row["download_percent"] if status == "downloading" else None,
                      "navidrome_id": row["navidrome_id"] if status == "ready" else None,
                      "added": entry["added"] if entry else None, "place": entry["position"] if entry else None, "reason": reason})
    picking = portion["finished"] is None
    return {"id": portion["id"], "created": portion["created"], "picking": picking,
            "done": not picking and not any(item["state"] in PENDING for item in items),
            "error": portion["error"], "ready": sum(item["state"] == "ready" for item in items), "items": items,
            "paused": state.pause_event.is_set(), "slskd_error": state.slskd_error,
            "navidrome_error": lookup["error"] if any(item["state"] == "indexing" for item in items) else None}
