"""HTTP API очереди, настроек и состояния."""
import json
import time

from flask import Blueprint, jsonify, render_template, request

from . import state
from .config import DOWNLOADING, FINISHED, MAX_STALL_SECONDS, RUNNING_SEARCHES, SEARCHING, STATUS_GROUPS, sql_list
from .db import connect, get_track, save_settings, settings
from .downloads import retry_track, schedule_download
from .playlists import queue_recommendations
from .slskd import abandon, cancel_race, cancel_transfer, stop_search

bp = Blueprint("queue", __name__)
LIST_COLUMNS = """id,title,query,status,pass,result,username,filename,filesize,bitrate,error,created,updated,
    first_pass_seconds,search_seconds_total,search_started_at,download_enabled,download_state,download_percent,
    download_retry_count,local_path,playlist_id,recommendation_id,json_array_length(candidates) AS candidate_count"""


def json_body():
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else {}


def integer(value, default, low, high):
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError):
        return default


@bp.get("/")
def index():
    return render_template("index.html")


@bp.get("/api/tracks")
def list_tracks():
    """Страница списка: новые сверху. Полное число записей — в заголовке X-Total-Count."""
    where, args = [], []
    group = request.args.get("group", "")
    if group:
        if group not in STATUS_GROUPS:
            return jsonify(error="Неизвестная группа состояний."), 400
        where.append(f"status IN {sql_list(STATUS_GROUPS[group])}")
    needle = request.args.get("q", "").strip().casefold()
    condition = " WHERE " + " AND ".join(where) if where else ""
    limit = integer(request.args.get("limit"), 500, 1, 1000)
    offset = integer(request.args.get("offset"), 0, 0, 10 ** 9)
    with connect() as db:
        if needle:
            # LOWER в SQLite не знает кириллицы.
            db.create_function("FOLD", 1, lambda value: str(value or "").casefold(), deterministic=True)
            condition += (" AND " if where else " WHERE ") + "INSTR(FOLD(title),?)>0"
            args.append(needle)
        total = db.execute("SELECT COUNT(*) FROM tracks" + condition, args).fetchone()[0]
        rows = db.execute(f"SELECT {LIST_COLUMNS} FROM tracks{condition} ORDER BY created DESC,rowid LIMIT ? OFFSET ?",
                          [*args, limit, offset]).fetchall()
    response = jsonify([dict(row) for row in rows])
    response.headers["X-Total-Count"] = str(total)
    return response


@bp.get("/api/tracks/summary")
def tracks_summary():
    """Счётчики по всей очереди, а не только по показанной странице."""
    now = time.time()
    with connect() as db:
        counts = {row["status"]: row["count"] for row in db.execute("SELECT status,COUNT(*) AS count FROM tracks GROUP BY status")}
        times = db.execute(f"""SELECT COALESCE(SUM(first_pass_seconds),0) AS first_pass,
            COALESCE(SUM(search_seconds_total),0) AS total,
            COALESCE(SUM(CASE WHEN status IN {sql_list(SEARCHING)} THEN MAX(0,?-search_started_at) END),0) AS running,
            COALESCE(SUM(CASE WHEN status='searching' THEN MAX(0,?-search_started_at) END),0) AS running_first
            FROM tracks""", (now, now)).fetchone()
    return jsonify(
        total=sum(counts.values()), staged=counts.get("staged", 0),
        groups={name: sum(counts.get(status, 0) for status in statuses) for name, statuses in STATUS_GROUPS.items()},
        first_pass_seconds=round(times["first_pass"] + times["running_first"], 1),
        search_seconds=round(times["total"] + times["running"], 1),
        search_wait=round(max(0, (state.search_resume_at or 0) - now)),
        paused=state.pause_event.is_set(), slskd_error=state.slskd_error)


@bp.post("/api/tracks")
def add_tracks():
    body = json_body()
    text = body.get("tracks", "")
    if not isinstance(text, str):
        return jsonify(error="Поле tracks должно быть строкой: один трек на строку."), 400
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return jsonify(error="Вставьте хотя бы один трек."), 400
    if len(lines) > 500:
        return jsonify(error="За раз можно добавить не больше 500 треков."), 400
    ids = body.get("recommendation_ids")
    ids = ids if isinstance(ids, list) else []
    items = [{"line": line, "id": str(ids[index]) if index < len(ids) and ids[index] else None}
             for index, line in enumerate(lines)]
    return jsonify(queue_recommendations(items, start=bool(body.get("start", True)), download=bool(body.get("download", True))))


@bp.delete("/api/tracks")
def clear_tracks():
    with connect() as db:
        db.execute(f"DELETE FROM tracks WHERE status IN {sql_list(FINISHED)}")
    return jsonify(ok=True)


@bp.delete("/api/tracks/<track_id>")
def delete_track(track_id):
    with connect() as db:
        row = db.execute("SELECT * FROM tracks WHERE id=?", (track_id,)).fetchone()
        if not row:
            return jsonify(error="Трек не найден."), 404
        db.execute("DELETE FROM tracks WHERE id=?", (track_id,))
    state.cleanup_pool.submit(abandon, [row])
    state.queue_event.set()
    return jsonify(ok=True)


@bp.post("/api/tracks/<track_id>/retry")
def retry_one(track_id):
    query = json_body().get("query")
    query = " ".join(query.split())[:500] if isinstance(query, str) else None
    if not get_track(track_id):
        return jsonify(error="Трек не найден."), 404
    if not retry_track(track_id, query):
        return jsonify(error="Трек сейчас обрабатывается. Дождитесь завершения или удалите его."), 409
    return jsonify(ok=True, paused=state.pause_event.is_set())


@bp.post("/api/tracks/retry-failed")
def retry_failed():
    with connect() as db:
        rows = db.execute("SELECT id FROM tracks WHERE status IN ('not_found','error','download_error')").fetchall()
    return jsonify(retried=sum(retry_track(row["id"]) for row in rows), paused=state.pause_event.is_set())


@bp.get("/api/tracks/<track_id>/candidates")
def list_candidates(track_id):
    track = get_track(track_id)
    if not track:
        return jsonify(error="Трек не найден."), 404
    return jsonify(items=json.loads(track["candidates"] or "[]"), username=track["username"], filename=track["filename"])


@bp.post("/api/tracks/<track_id>/download")
def download_one(track_id):
    """Скачать найденный файл или другой файл из сохранённых результатов поиска."""
    track = get_track(track_id)
    if not track:
        return jsonify(error="Трек не найден."), 404
    body = json_body()
    candidate = None
    if body.get("filename"):
        candidate = next((item for item in json.loads(track["candidates"] or "[]")
                          if item["username"] == body.get("username") and item["filename"] == body["filename"]), None)
        if not candidate:
            return jsonify(error="Этого файла нет в результатах поиска. Повторите поиск."), 400
    elif not track["filename"]:
        return jsonify(error="Файл ещё не найден."), 400
    allowed = ("found", "download_error", "not_found", "download_queued", "downloading") if candidate else ("found", "download_error")
    same = candidate and (candidate["username"], candidate["filename"]) == (track["username"], track["filename"])
    if track["status"] in ("download_queued", "downloading"):
        if same:
            return jsonify(error="Этот файл уже скачивается."), 409
    if not schedule_download(track_id, candidate, allowed):
        return jsonify(error="Сейчас для этого трека нельзя начать скачивание."), 409
    if track["status"] in ("download_queued", "downloading"):
        state.cleanup_pool.submit(cancel_transfer, track["username"], track["filename"], track["download_id"])
        state.cleanup_pool.submit(cancel_race, track)
    return jsonify(ok=True)


@bp.post("/api/tracks/<track_id>/move")
def move_one(track_id):
    """Сбросить счётчик попыток переноса готового файла."""
    with connect() as db:
        changed = db.execute("""UPDATE tracks SET move_attempts=0,updated=0 WHERE id=? AND status='downloaded'
            AND COALESCE(local_path,'')=''""", (track_id,)).rowcount
    if not changed:
        return jsonify(error="Файл уже перенесён или ещё не скачан."), 409
    return jsonify(ok=True)


@bp.post("/api/tracks/start-staged")
def start_staged_tracks():
    with state.lock:
        state.set_paused(False)
        with connect() as db:
            started = db.execute("UPDATE tracks SET status='queued',updated=? WHERE status='staged'", (time.time(),)).rowcount
    state.queue_event.set()
    return jsonify(started=started)


def stop_searching():
    with state.lock:
        state.stop_epoch += 1
        state.set_paused(True)
    state.queue_event.clear()


@bp.post("/api/tracks/stop-clear")
def stop_and_clear_tracks():
    stop_searching()
    with connect() as db:
        rows = db.execute(f"SELECT * FROM tracks WHERE status IN {sql_list((*SEARCHING, *DOWNLOADING))}").fetchall()
        db.execute("DELETE FROM tracks")
    # Отмена сотен передач может занять минуты, поэтому выполняется в фоне.
    state.cleanup_pool.submit(abandon, rows)
    return jsonify(ok=True, paused=True, cleared=True)


@bp.post("/api/tracks/download-found")
def download_found_tracks():
    with connect() as db:
        rows = db.execute("SELECT id FROM tracks WHERE status='found' ORDER BY created").fetchall()
    return jsonify(queued=sum(schedule_download(row["id"]) for row in rows))


@bp.get("/api/control")
def get_control():
    return jsonify(paused=state.pause_event.is_set())


@bp.post("/api/control")
def set_control():
    action = json_body().get("action")
    if action == "stop":
        stop_searching()
        with connect() as db:
            rows = db.execute(f"SELECT search_id FROM tracks WHERE search_id IS NOT NULL AND status IN {sql_list(SEARCHING)}").fetchall()
        for row in rows:
            stop_search(row["search_id"])
        return jsonify(ok=True, paused=True)
    if action == "resume":
        state.set_paused(False)
        state.queue_event.set()
        return jsonify(ok=True, paused=False)
    return jsonify(error="Ожидалось действие stop или resume."), 400


@bp.get("/api/health/queue")
def queue_health():
    """Сводное состояние без списка треков."""
    now = time.time()
    cfg = settings()
    waiting_statuses = ("queued", "retry_wait", "retry_queued", "error_queued", "sequential_queued")
    with connect() as db:
        counts = {row["status"]: row["count"] for row in db.execute("SELECT status,COUNT(*) AS count FROM tracks GROUP BY status")}
        active_rows = db.execute(f"""SELECT title,status,pass,updated,search_started_at FROM tracks
            WHERE status IN {sql_list((*RUNNING_SEARCHES, *DOWNLOADING))}""").fetchall()
    searches = sum(counts.get(status, 0) for status in RUNNING_SEARCHES)
    downloads = sum(counts.get(status, 0) for status in DOWNLOADING)
    waiting = sum(counts.get(status, 0) for status in waiting_statuses)
    suspected_stuck = []
    for row in active_rows:
        age = max(0, int(now - (row["updated"] or now)))
        if row["status"] == "claimed":
            limit = 30
        elif row["status"] in SEARCHING:
            age = max(0, int(now - (row["search_started_at"] or row["updated"] or now)))
            limit = (cfg["retry_seconds"] if row["pass"] >= 2 else cfg["search_seconds"]) + 75
        elif row["status"] == "download_queuing":
            limit = 60
        else:
            # Монитор загрузок обновляет эти записи каждую секунду.
            limit = 15
        if age > limit:
            suspected_stuck.append({"title": row["title"], "status": row["status"], "age_seconds": age})
    with state.lock:
        workers, last_error = state.active, state.scheduler_last_error
        last_error_at, last_cycle_at = state.scheduler_last_error_at, state.scheduler_last_cycle_at
    alive = bool(state.scheduler_thread and state.scheduler_thread.is_alive())
    paused = state.pause_event.is_set()
    if not alive or suspected_stuck or state.slskd_error or (last_error and (waiting or downloads)):
        overall = "attention"
    elif searches or downloads:
        overall = "running"
    elif waiting:
        overall = "paused" if paused else "queued"
    else:
        overall = "idle"
    return jsonify(
        state=overall, paused=paused, slskd_error=state.slskd_error,
        scheduler={"alive": alive, "wake_pending": state.queue_event.is_set(), "last_cycle_at": last_cycle_at,
                   "last_error": last_error, "last_error_at": last_error_at},
        activity={"searches": searches, "downloads": downloads, "workers": workers, "waiting": waiting,
                  "staged": counts.get("staged", 0)},
        status_counts=counts, suspected_stuck=suspected_stuck, checked_at=now)


@bp.get("/api/health/live")
def liveness():
    """Проверка для Docker: приложение отвечает, база читается, планировщик жив."""
    settings()
    alive = bool(state.scheduler_thread and state.scheduler_thread.is_alive())
    return jsonify(ok=alive), 200 if alive else 503


@bp.get("/api/settings")
def get_settings():
    cfg = settings()
    cfg["api_key_set"] = bool(cfg.pop("api_key"))
    cfg["lastfm_api_key_set"] = bool(cfg.pop("lastfm_api_key"))
    cfg["lastfm_shared_secret_set"] = bool(cfg.pop("lastfm_shared_secret"))
    for key in ("lastfm_session_key", "lastfm_auth_token", "paused", "wave_artists",
                "navidrome_url", "navidrome_username", "navidrome_password", "navidrome_enabled", "wave_history_share",
                "wave_forgotten_at", "wave_log_from", "wave_history_log_from", "api_access_key_hash"):
        cfg.pop(key, None)
    return jsonify(cfg)


@bp.put("/api/settings")
def put_settings():
    body = json_body()
    current = settings()
    try:
        values = {"slskd_url": str(body.get("slskd_url", current["slskd_url"])).strip().rstrip("/")}
        for key, low, high in (("search_seconds", 2, 600), ("retry_seconds", 5, 1800), ("concurrency", 1, 32),
                               ("match_threshold", 10, 90), ("retry_match_threshold", 10, 90),
                               ("download_stall_seconds", 1, MAX_STALL_SECONDS), ("download_max_retries", 1, 5)):
            values[key] = max(low, min(high, int(body.get(key, current[key]))))
        for key in ("retry_enabled", "burst_searches", "fast_search"):
            values[key] = str(bool(body.get(key, current[key]))).lower()
        if not values["slskd_url"].startswith(("http://", "https://")):
            raise ValueError("Укажите адрес slskd с http:// или https://")
        if body.get("api_key"):
            values["api_key"] = str(body["api_key"]).strip()
    except (TypeError, ValueError) as exc:
        return jsonify(error=str(exc)), 400
    save_settings(values)
    return jsonify(ok=True)
