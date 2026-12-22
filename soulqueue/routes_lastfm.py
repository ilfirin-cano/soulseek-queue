"""HTTP API подключения Last.fm и рекомендаций."""
from urllib.parse import urlencode

from flask import Blueprint, jsonify

from .config import RECENT_PLAYLIST_ID
from .db import connect, settings
from .lastfm import lastfm_call, lastfm_recommendations
from .playlists import queue_recommendations, store_recent_recommendations
from .routes_queue import json_body

bp = Blueprint("lastfm", __name__)


@bp.get("/api/lastfm/config")
def get_lastfm_config():
    cfg = settings()
    return jsonify(api_key_set=bool(cfg["lastfm_api_key"]), secret_set=bool(cfg["lastfm_shared_secret"]),
                   connected=bool(cfg["lastfm_session_key"]), auth_pending=bool(cfg["lastfm_auth_token"]),
                   username=cfg["lastfm_username"])


@bp.put("/api/lastfm/config")
def put_lastfm_config():
    body = json_body()
    values = {}
    for field, key in (("api_key", "lastfm_api_key"), ("shared_secret", "lastfm_shared_secret")):
        value = str(body.get(field, "")).strip()
        if value:
            values[key] = value
    username = str(body.get("username", "")).strip()
    if username:
        values["lastfm_username"] = username
    if not settings()["lastfm_api_key"] and "lastfm_api_key" not in values:
        return jsonify(error="Введите API key Last.fm."), 400
    if not settings()["lastfm_shared_secret"] and "lastfm_shared_secret" not in values:
        return jsonify(error="Введите Shared Secret Last.fm."), 400
    if values:
        with connect() as db:
            if ("lastfm_api_key" in values and values["lastfm_api_key"] != settings()["lastfm_api_key"]) or ("lastfm_shared_secret" in values and values["lastfm_shared_secret"] != settings()["lastfm_shared_secret"]):
                db.execute("UPDATE settings SET value='' WHERE key IN ('lastfm_session_key','lastfm_auth_token')")
            db.executemany("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                           [(key, value) for key, value in values.items()])
    return jsonify(ok=True)


@bp.post("/api/lastfm/auth/start")
def lastfm_auth_start():
    try:
        token = lastfm_call("auth.getToken", signed=True).get("token")
        if not token:
            raise ValueError("Last.fm не вернул токен авторизации.")
        with connect() as db:
            db.execute("UPDATE settings SET value=? WHERE key='lastfm_auth_token'", (token,))
        cfg = settings()
        return jsonify(url="https://www.last.fm/api/auth/?" + urlencode({"api_key": cfg["lastfm_api_key"], "token": token}))
    except Exception as exc:
        return jsonify(error=str(exc)), 400


@bp.post("/api/lastfm/auth/complete")
def lastfm_auth_complete():
    try:
        token = settings()["lastfm_auth_token"]
        if not token:
            raise ValueError("Сначала нажмите «Подключить Last.fm» и подтвердите доступ.")
        session = lastfm_call("auth.getSession", {"token": token}, signed=True).get("session", {})
        if not session.get("key"):
            raise ValueError("Last.fm не вернул ключ сессии.")
        with connect() as db:
            db.executemany("UPDATE settings SET value=? WHERE key=?", [
                (session["key"], "lastfm_session_key"), (session.get("name", ""), "lastfm_username"), ("", "lastfm_auth_token")])
        return jsonify(connected=True, username=session.get("name", ""))
    except Exception as exc:
        return jsonify(error=str(exc)), 400


@bp.delete("/api/lastfm/session")
def delete_lastfm_session():
    with connect() as db:
        db.executemany("UPDATE settings SET value='' WHERE key=?", [("lastfm_session_key",), ("lastfm_auth_token",), ("lastfm_username",)])
    return jsonify(ok=True)


@bp.post("/api/lastfm/recommendations")
def get_lastfm_recommendations():
    try:
        body = json_body()
        items = lastfm_recommendations(body)
        playlist_id = None
        if body.get("mode") == RECENT_PLAYLIST_ID:
            items = store_recent_recommendations(items)
            playlist_id = RECENT_PLAYLIST_ID
        result = {"items": items, "playlist_id": playlist_id}
        if body.get("queue"):
            result["queue"] = queue_recommendations(
                items,
                start=bool(body.get("start", True)),
                download=bool(body.get("download", True)),
            )
        return jsonify(result)
    except Exception as exc:
        return jsonify(error=str(exc)), 400
