"""HTTP API для плеера: /api/v1, вход только с ключом. И управление этим ключом из веб-интерфейса."""
import hashlib
import hmac
import secrets

from flask import Blueprint, jsonify, request

from . import navidrome, portions, state, wave
from .config import API_ACCESS_KEY
from .db import save_settings, settings
from .routes_queue import json_body

bp = Blueprint("player", __name__, url_prefix="/api/v1")
key_bp = Blueprint("access_key", __name__)


def digest(key):
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def expected_digest():
    """Хеш действующего ключа; пусто, если ключа нет. Ключ из окружения важнее созданного в интерфейсе."""
    return digest(API_ACCESS_KEY) if API_ACCESS_KEY else settings()["api_access_key_hash"]


@bp.before_request
def check_key():
    expected = expected_digest()
    if not expected:
        return jsonify(error="Ключ доступа ещё не создан. Создайте его в настройках приложения."), 401
    if not hmac.compare_digest(digest(request.headers.get("X-API-Key", "")), expected):
        return jsonify(error="Неверный ключ доступа. Передайте его в заголовке X-API-Key."), 401
    return None


@bp.get("/status")
def status():
    """Проверка ключа и связи; running — номер порции, которая подбирается сейчас."""
    return jsonify(ok=True, running=wave.current_run(), paused=state.pause_event.is_set(),
                   slskd_error=state.slskd_error, navidrome=navidrome.configured())


@bp.post("/wave")
def start():
    """Заказать следующую порцию. Пока одна подбирается, вторая не начинается."""
    body = json_body()
    try:
        portion_id, started = wave.start(body.get("limit", 15), str(body.get("level", "known")), str(body.get("source", "auto")),
                                         shares=body.get("source_shares"))
    except (TypeError, ValueError) as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(id=portion_id, started=started), 202


@bp.get("/wave/<portion_id>")
def portion(portion_id):
    result = portions.payload(portion_id)
    if result is None:
        return jsonify(error="Порция не найдена."), 404
    return jsonify(result)


@key_bp.get("/api/access-key")
def key_state():
    return jsonify(set=bool(expected_digest()), from_env=bool(API_ACCESS_KEY))


@key_bp.post("/api/access-key")
def create_key():
    """Создать ключ или заменить прежний. Сам ключ виден только в этом ответе."""
    if API_ACCESS_KEY:
        return jsonify(error="Ключ задан переменной API_ACCESS_KEY, поменяйте его там."), 409
    key = secrets.token_urlsafe(32)
    save_settings({"api_access_key_hash": digest(key)})
    return jsonify(key=key), 201


@key_bp.delete("/api/access-key")
def delete_key():
    if API_ACCESS_KEY:
        return jsonify(error="Ключ задан переменной API_ACCESS_KEY, уберите его там."), 409
    save_settings({"api_access_key_hash": ""})
    return jsonify(ok=True)
