"""HTTP API плейлистов рекомендаций."""
import io
import re
import time
import uuid

from flask import Blueprint, jsonify, send_file

from . import playlists, portions, wave, waves
from .config import RECENT_PLAYLIST_ID, is_request
from .db import connect
from .downloads import retry_track, schedule_download
from .lastfm import lastfm_recommendations
from .routes_queue import json_body

bp = Blueprint("playlists", __name__)


def given_items(value):
    """Рекомендации, уже показанные пользователю: сохраняются без нового запроса к Last.fm."""
    if not isinstance(value, list) or len(value) > 200:
        raise ValueError("items должен быть списком до 200 рекомендаций.")
    items = []
    for raw in value:
        if isinstance(raw, dict) and str(raw.get("artist") or "").strip():
            url = str(raw.get("url") or "")
            items.append({"artist": str(raw["artist"]).strip()[:300], "title": str(raw.get("title") or "").strip()[:300],
                          "match": raw.get("match") if isinstance(raw.get("match"), (int, float, str)) else None,
                          "source": str(raw.get("source") or "")[:500],
                          "url": url if url.startswith(("https://", "http://")) else ""})
    if not items:
        raise ValueError("Выберите хотя бы одну рекомендацию.")
    return items


@bp.get("/api/playlists")
def list_all():
    return jsonify(playlists=playlists.list_playlists())


@bp.post("/api/playlists")
def create():
    try:
        body = json_body()
        mode = str(body.get("mode", "top_tracks"))
        requested_id = str(body.get("playlist_id", "")).strip()
        if requested_id and not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", requested_id):
            raise ValueError("playlist_id должен содержать только латинские буквы, цифры, _ или - (до 80 символов).")
        given = body.get("items") is not None
        items = given_items(body["items"]) if given else lastfm_recommendations(body)
        # Выбранные вручную треки не должны заменить автоматический плейлист недавних прослушиваний.
        playlist_id = requested_id or (RECENT_PLAYLIST_ID if mode == RECENT_PLAYLIST_ID and not given else str(uuid.uuid4()))
        name = playlists.recommendation_playlist_name(body)
        if playlist_id != RECENT_PLAYLIST_ID:
            name = playlists.unique_playlist_name(name, playlist_id)
        if is_request(playlist_id):
            about = wave.checked_about(body.get("about"))
            if about:
                # Место могли занять, пока список подбирали и просматривали.
                playlist_id, name = wave.playlist_of(about)
                name = playlists.unique_playlist_name(name, playlist_id)
            playlists.start_request(playlist_id, str(body.get("run") or "")[:64], time.time(), about)
        items = playlists.store_recommendation_playlist(items, playlist_id, name, mode)
        result = {"playlist_id": playlist_id, "name": name, "category": mode, "items": items}
        if body.get("queue"):
            result["queue"] = playlists.queue_recommendations(
                items, start=bool(body.get("start", True)), download=bool(body.get("download", True)))
            if is_request(playlist_id):
                show_to_player(waves.get(playlist_id).run, items)
        else:
            playlists.sync_navidrome_playlist()
        return jsonify(result), 201
    except Exception as exc:
        return jsonify(error=str(exc)), 400


def show_to_player(run, items):
    """Волна, выбранная в веб-интерфейсе, видна плееру так же, как заказанная им самим."""
    if not portions.known([run]):
        portions.begin(run)
    portions.add(run, items)
    portions.finish(run)


@bp.get("/api/playlists/<playlist_id>")
def get_one(playlist_id):
    playlist = playlists.playlist_payload(playlist_id)
    if playlist is None:
        return jsonify(error="Плейлист не найден."), 404
    return jsonify(playlist)


@bp.delete("/api/playlists/<playlist_id>")
def delete_one(playlist_id):
    if is_request(playlist_id):
        wave.abandon([playlist_id])
        deleted = playlists.remove_request(playlist_id)
    else:
        deleted = playlists.delete_playlist(playlist_id)
    if not deleted:
        return jsonify(error="Плейлист не найден."), 404
    return jsonify(ok=True)


@bp.post("/api/playlists/<playlist_id>/queue")
def queue_missing(playlist_id):
    """Поставить на поиск и скачивание треки плейлиста, которых ещё нет."""
    playlist = playlists.playlist_payload(playlist_id)
    if playlist is None:
        return jsonify(error="Плейлист не найден."), 404
    missing = [item for item in playlist["items"] if not item["available"]]
    # Неудачные треки уже есть в очереди: им нужен новый поиск, а не вторая запись.
    retried = sum(retry_track(item["track_id"]) for item in missing
                  if item["download_status"] in ("not_found", "error", "download_error"))
    result = playlists.queue_recommendations(missing)
    return jsonify({**result, "retried": retried, "skipped": result["skipped"] - retried})


@bp.post("/api/playlists/<playlist_id>/download-found")
def download_found(playlist_id):
    """Скачать найденные файлы из текущего списка плейлиста."""
    with connect() as db:
        rows = db.execute("""SELECT t.id FROM recommendation_items ri JOIN tracks t ON t.id=ri.track_id
            WHERE ri.playlist_id=? AND t.status='found' ORDER BY ri.position""", (playlist_id,)).fetchall()
    return jsonify(queued=sum(schedule_download(row["id"]) for row in rows))


@bp.get("/api/playlists/<playlist_id>/download")
def download_m3u(playlist_id):
    playlist = playlists.playlist_payload(playlist_id)
    if playlist is None:
        return jsonify(error="Плейлист не найден."), 404
    data = io.BytesIO(playlists._playlist_m3u_content(playlist_id).encode("utf-8-sig"))
    return send_file(data, mimetype="audio/x-mpegurl", as_attachment=True, download_name=f"{playlist['name']}.m3u")
