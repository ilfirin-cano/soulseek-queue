"""HTTP API «Волны»."""
import logging

from flask import Blueprint, jsonify

from . import navidrome, wave
from .routes_queue import json_body

bp = Blueprint("wave", __name__)
log = logging.getLogger("soulqueue")


@bp.get("/api/wave/config")
def get_config():
    return jsonify(artists=wave.artists(), history=wave.history_size(), navidrome=navidrome.configured(),
                   playlist_id=wave.PLAYLIST_ID, playlist_name=wave.PLAYLIST_NAME)


@bp.put("/api/wave/config")
def put_config():
    names = json_body().get("artists")
    if not isinstance(names, list):
        return jsonify(error="artists должен быть списком исполнителей."), 400
    try:
        return jsonify(artists=wave.save_artists(names))
    except ValueError as exc:
        return jsonify(error=str(exc)), 400


@bp.post("/api/wave/history")
def post_history():
    text = json_body().get("text")
    if not isinstance(text, str) or not text.strip():
        return jsonify(error="Файл истории пуст."), 400
    try:
        return jsonify(history=wave.import_history(text))
    except ValueError as exc:
        return jsonify(error=str(exc)), 400


@bp.delete("/api/wave/history")
def delete_history():
    wave.clear_history()
    return jsonify(ok=True)


@bp.post("/api/wave/recommendations")
def recommendations():
    """Только подобрать список: поиск в Soulseek и скачивание запускаются отдельно."""
    body = json_body()
    try:
        return jsonify(wave.recommend(body.get("limit", 25), str(body.get("level", "known")), str(body.get("source", "auto"))))
    except (TypeError, ValueError) as exc:
        return jsonify(error=str(exc)), 400
    except Exception:
        log.exception("Wave failed")
        return jsonify(error="Не удалось подобрать треки. Подробности — в журнале приложения."), 500
