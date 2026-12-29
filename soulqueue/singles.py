"""Отдельные треки, которые пользователь нашёл сам: скачать через slskd и показать плееру, что с ними."""
import threading
import time
import uuid

from . import navidrome, portions, state
from .catalog import item_key
from .config import DOWNLOADS_PLAYLIST_ID
from .db import connect, person
from .downloads import retry_track
from .playlists import own_id, queue_recommendations
from .wave_sources import norm

KEEP = 200    # столько последних загрузок помнится; файлы и плейлист от этого не зависят
order_lock = threading.Lock()


def listing():
    """Последние загрузки, новые сверху, в том же виде, что и треки порции, и с ключом key из поиска."""
    portion = portions.payload(own_id(DOWNLOADS_PLAYLIST_ID))
    if not portion:
        return {"items": [], "done": True, "paused": state.pause_event.is_set(), "slskd_error": state.slskd_error, "navidrome_error": None}
    items = [{"key": item_key(item["artist"], item["title"]), **{name: item[name] for name in
              ("artist", "title", "state", "percent", "navidrome_id", "reason")}} for item in reversed(portion["items"])]
    return {"items": items, **{name: portion[name] for name in ("done", "paused", "slskd_error", "navidrome_error")}}


def order(artist, title):
    """Скачать один трек. Вернуть (загрузка, новая ли она): то, что уже скачано или скачивается, второй раз не заказывается."""
    artist, title = (" ".join(str(value or "").split())[:300] for value in (artist, title))
    if not norm(artist) or not norm(title):
        raise ValueError("Укажите исполнителя и название трека.")
    key, downloads_id = item_key(artist, title), own_id(DOWNLOADS_PLAYLIST_ID)
    with order_lock:
        known = next((item for item in listing()["items"] if item["key"] == key), None)
        if known and known["state"] in (*portions.PENDING, "ready"):
            _resume()
            return known, False
        with connect() as db:
            rows = [row for row in db.execute("""SELECT p.id,p.artist,p.title,p.track_id,p.path,t.status FROM wave_portion_items p
                LEFT JOIN tracks t ON t.id=p.track_id WHERE p.portion_id=? ORDER BY p.id DESC""", (downloads_id,))
                    if item_key(row["artist"], row["title"]) == key]
        if known and known["state"] == "failed" and rows[0]["path"]:
            # Файл на месте, его не увидел Navidrome: качать заново незачем, нужно только поискать ещё раз.
            with connect() as db:
                db.execute("UPDATE wave_portion_items SET file_at=? WHERE id=?", (time.time(), rows[0]["id"]))
            navidrome.request_scan()
            return listing_item(key), True
        # Прежняя неудача заменяется новой попыткой, чтобы трек был в списке один раз.
        track_id = next((row["track_id"] for row in rows if row["status"] and retry_track(row["track_id"])), None)
        _resume()
        if not track_id:
            batch = str(uuid.uuid4())
            queue_recommendations([{"line": f"{artist} - {title}"}], batch=(batch, time.time()),
                                  playlist_id=downloads_id if person.get() else None)
            with connect() as db:
                track_id = db.execute("SELECT id FROM tracks WHERE batch_id=?", (batch,)).fetchone()["id"]
        with connect() as db:
            db.executemany("DELETE FROM wave_portion_items WHERE id=?", [(row["id"],) for row in rows])
        portions.add_track(downloads_id, artist, title, track_id)
        with connect() as db:
            db.execute("""DELETE FROM wave_portion_items WHERE portion_id=? AND id NOT IN (SELECT id FROM wave_portion_items
                WHERE portion_id=? ORDER BY id DESC LIMIT ?)""", (downloads_id, downloads_id, KEEP))
        return listing_item(key), True


def listing_item(key):
    return next(item for item in listing()["items"] if item["key"] == key)


def _resume():
    """Просьба скачать снимает паузу очереди, как и заказ волны."""
    if state.pause_event.is_set():
        with state.lock:
            state.set_paused(False)
        state.queue_event.set()
