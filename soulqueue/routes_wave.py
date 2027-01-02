"""HTTP API «Волны» и подключения к Navidrome."""
import logging

from flask import Blueprint, jsonify, request

from . import autofill, navidrome, prefs, wave
from .db import save_settings, settings
from .routes_queue import json_body

bp = Blueprint("wave", __name__)
log = logging.getLogger("soulqueue")


@bp.get("/api/wave/config")
def get_config():
    return jsonify(artists=wave.artists(), history=wave.history_size(), navidrome=navidrome.configured(),
                   navidrome_off=all(navidrome.connection()) and not navidrome.enabled(),
                   history_share=wave.history_share(), unheard_share=prefs.number("unheard"), seeds=wave.SEEDS,
                   source_shares=prefs.source_shares(), sources=list(wave.NAMES.items()),
                   playlist_id=wave.PLAYLIST_ID, playlist_name=wave.PLAYLIST_NAME,
                   kinds=[{"kind": kind.id, "title": kind.title, "note": kind.note, "asks": kind.asks} for kind in wave.KINDS.values()],
                   running=wave.any_run(),
                   autofill=autofill.summary())


@bp.put("/api/wave/config")
def put_config():
    body = json_body()
    names, share = body.get("artists", wave.artists()), body.get("history_share", wave.history_share())
    if not isinstance(names, list):
        return jsonify(error="artists должен быть списком исполнителей."), 400
    refill = body.get("autofill", autofill.enabled())
    if not isinstance(refill, bool):
        return jsonify(error="autofill должен быть true или false."), 400
    try:
        share = int(share)
        if not 0 <= share <= 100:
            raise ValueError("Доля песен из прослушиваний — от 0 до 100 процентов.")
        # Сначала проверяется всё, чтобы при ошибке не сохранилась половина настроек.
        shares = prefs.checked_shares(body["source_shares"]) if "source_shares" in body else prefs.source_shares()
        unheard = prefs.checked_number(prefs.NUMBERS["unheard"], int(body.get("unheard_share", prefs.number("unheard"))))
        names = wave.save_artists(names)
        save_settings({"wave_history_share": share, "wave_unheard": unheard, "wave_autofill": str(refill).lower()})
        return jsonify(artists=names, history_share=share, unheard_share=unheard, source_shares=prefs.save_shares(shares))
    except (TypeError, ValueError) as exc:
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


@bp.get("/api/wave/exclusions")
def exclusions():
    """Какие треки сейчас не предлагаются или предлагаются реже, почему и до какого времени."""
    return jsonify(wave.exclusions(request.args.get("reason", ""), request.args.get("q", ""),
                                   max(0, request.args.get("offset", 0, type=int))))


@bp.post("/api/wave/forget")
def forget():
    """Забыть показанное и уже имеющееся, чтобы «Волна» могла предложить это снова."""
    return jsonify(wave.forget())


@bp.post("/api/wave/recommendations")
def recommendations():
    """Только подобрать список: поиск в Soulseek и скачивание запускаются отдельно."""
    body = json_body()
    try:
        about, job = wave.checked_about(body.get("about")), str(body.get("job") or "")[:64]
        result = wave.recommend(body.get("limit", 25), str(body.get("level", "known")), str(body.get("source", "auto")),
                                body.get("source_shares"), job, about=about)
        playlist_id, name = wave.playlist_of(about)
        # С этими полями выбранное отправляется в POST /api/playlists.
        return jsonify(**result, playlist={"playlist_id": playlist_id, "name": name, "mode": "wave", "run": job, "about": about})
    except (TypeError, ValueError) as exc:
        return jsonify(error=str(exc)), 400
    except Exception:
        log.exception("Wave failed")
        return jsonify(error="Не удалось подобрать треки. Подробности — в журнале приложения."), 500


@bp.post("/api/wave/start")
def start():
    """Подбирать и сразу искать: первые треки уходят в Soulseek, пока остальные ещё подбираются."""
    body = json_body()
    try:
        job, started = wave.start(body.get("limit", 25), str(body.get("level", "known")), str(body.get("source", "auto")),
                                  bool(body.get("download", True)), str(body.get("job") or "")[:64], body.get("source_shares"), body.get("about"))
        playlist_id = wave.place_of(job) or wave.playlist_of(wave.checked_about(body.get("about")))[0]
        name = wave.name_of(playlist_id)
    except (TypeError, ValueError) as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(job=job, started=started, playlist_id=playlist_id, playlist_name=name), 202


@bp.get("/api/wave/progress/<job_id>")
def wave_progress(job_id):
    """Чем занят подбор прямо сейчас. Пустой ответ — ещё не начался или уже забыт."""
    return jsonify(wave.progress(job_id) or {})


@bp.get("/api/wave/variants/<job_id>")
def wave_variants(job_id):
    """Всё, что предложили источники за подбор, с итогом отбора каждого трека."""
    items = wave.variants(job_id)
    if items is None:
        return jsonify(error="Варианты этого подбора уже не хранятся. Подберите треки заново."), 404
    return jsonify(items=items)


@bp.get("/api/wave/log")
def wave_log():
    """Подробный лог последнего подбора, поиска и скачивания."""
    return jsonify(entries=wave.full_log())


@bp.delete("/api/wave/log")
def clear_wave_log():
    wave.clear_log()
    return jsonify(ok=True)


@bp.get("/api/wave/log/history")
def wave_history_log():
    """Постоянный лог всех подборов, новые строки сверху; before — номер строки, раньше которой читать."""
    entries, more = wave.history_log(request.args.get("before", type=int))
    return jsonify(entries=entries, more=more)


@bp.delete("/api/wave/log/history")
def clear_wave_history_log():
    wave.clear_log(history=True)
    return jsonify(ok=True)


@bp.get("/api/navidrome")
def get_navidrome():
    url, username, password = navidrome.connection()
    return jsonify(url=url, username=username, password_set=bool(password), connected=all(navidrome.connection()), enabled=navidrome.enabled(),
                   saved=bool(settings()["navidrome_url"]))


@bp.put("/api/navidrome")
def put_navidrome():
    """Проверить подключение и сохранить его, только если Navidrome принял вход."""
    body = json_body()
    url, username = str(body.get("url") or "").strip().rstrip("/"), str(body.get("username") or "").strip()
    password, current = str(body.get("password") or ""), navidrome.connection()
    if not url.startswith(("http://", "https://")):
        return jsonify(error="Укажите адрес Navidrome с http:// или https://"), 400
    # Сохранённый пароль не отправляем на новый адрес.
    if not password and (url, username) == current[:2]:
        password = current[2]
    if not username or not password:
        return jsonify(error="Укажите имя пользователя и пароль Navidrome."), 400
    try:
        navidrome.navidrome_call("ping", wait_seconds=6, access=(url, username, password))
    except RuntimeError as exc:
        return jsonify(error=f"{exc}. Подключение не сохранено."), 400
    save_settings({"navidrome_url": url, "navidrome_username": username, "navidrome_password": password,
                   "navidrome_enabled": "true"})
    wave.forget_navidrome()
    return jsonify(ok=True)


@bp.patch("/api/navidrome")
def switch_navidrome():
    """Временно выключить или снова включить, не трогая адрес и вход."""
    value = json_body().get("enabled")
    if not isinstance(value, bool):
        return jsonify(error="enabled должен быть true или false."), 400
    save_settings({"navidrome_enabled": str(value).lower()})
    wave.forget_navidrome()
    return jsonify(enabled=value)


@bp.delete("/api/navidrome")
def delete_navidrome():
    save_settings({"navidrome_url": "", "navidrome_username": "", "navidrome_password": ""})
    wave.forget_navidrome()
    return jsonify(connected=all(navidrome.connection()))
