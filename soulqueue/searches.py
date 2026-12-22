"""Поиски в slskd и планировщик очереди."""
import json
import logging
import time
import uuid

from . import state
from .config import RUNNING_SEARCHES, sql_list
from .db import connect, get_track, settings, update_track
from .downloads import candidate_fields, schedule_download
from .matching import choose_file, rank_files
from .slskd import api_request, search_responses, stop_search

log = logging.getLogger("soulqueue")
WAITING_STATUS = {1: "queued", 2: "retry_queued", 3: "sequential_queued"}
RUNNING_STATUS = {1: "searching", 2: "retrying", 3: "sequential_searching"}
KEPT_CANDIDATES = 20


def _stopped_since(epoch):
    with state.lock:
        return state.stop_epoch != epoch


def process_track(track_id):
    with state.lock:
        state.active += 1
        epoch = state.stop_epoch
    started = None
    try:
        track = get_track(track_id)
        if not track or track["status"] != "claimed":
            return
        cfg = settings()
        search_pass = track["pass"]
        repeated = search_pass >= 2
        threshold = cfg["retry_match_threshold"] if repeated else cfg["match_threshold"]
        duration = cfg["retry_seconds"] if repeated else cfg["search_seconds"]
        if state.pause_event.is_set():
            update_track(track_id, status=WAITING_STATUS[search_pass], result="Ожидает возобновления")
            return
        started = time.monotonic()
        if not update_track(track_id, status=RUNNING_STATUS[search_pass], error=None, search_started_at=time.time(),
                            result=f"Запрос: {track['query']} · {duration} с · порог {threshold}%"):
            return

        def timing():
            elapsed = round(time.monotonic() - started, 2)
            values = {"search_seconds_total": round((track["search_seconds_total"] or 0) + elapsed, 2),
                      "search_started_at": None, "search_id": None}
            if search_pass == 1:
                values["first_pass_seconds"] = elapsed
            return values

        def back_to_queue():
            update_track(track_id, status=WAITING_STATUS[search_pass],
                         result="Поиск остановлен · трек оставлен в очереди", **timing())

        search_id = str(uuid.uuid4())
        try:
            api_request("POST", "/searches", json={
                "id": search_id, "searchText": track["query"], "searchTimeout": duration * 1000,
                "responseLimit": 100, "fileLimit": 1000,
            })
            kept = update_track(track_id, search_id=search_id)
            if not kept or _stopped_since(epoch):
                stop_search(search_id)
            if not kept:
                return
            responses, search_state = search_responses(search_id, duration)
        except Exception as exc:
            if _stopped_since(epoch):
                back_to_queue()
            elif search_pass == 1:
                update_track(track_id, status="retry_wait", **{"pass": 2}, **timing(),
                             result=f"Ошибка первого поиска · будет повтор после первичного прохода: {str(exc)[:280]}")
            elif search_pass == 2:
                update_track(track_id, status="error_queued", **{"pass": 3}, **timing(),
                             result=f"Ошибка повторного поиска · будет последовательная попытка: {str(exc)[:280]}")
            else:
                update_track(track_id, status="error", **timing(),
                             result=f"Ошибка последовательного поиска: {str(exc)[:320]}")
            return
        if _stopped_since(epoch):
            back_to_queue()
            return

        try:
            excluded = json.loads(track["download_attempted_sources"] or "[]")
        except (TypeError, ValueError):
            excluded = []
        ranked = rank_files(responses, track["title"], excluded)
        best = choose_file(ranked, threshold / 100)
        candidates = json.dumps(ranked[:KEPT_CANDIDATES], ensure_ascii=False)
        file_count = sum(len(peer.get("files") or []) for peer in responses if isinstance(peer, dict))
        summary = f"Ответили пользователей: {len(responses)} · файлов: {file_count} · похожих: {len(ranked)} · {search_state}"
        if not best:
            closest = max(ranked, key=lambda item: item["score"], default=None)
            detail = (f"лучшее совпадение {closest['score']:.0%} (порог {threshold}%) · {closest['filename']}"
                      if closest else "подходящих аудиофайлов нет")
            if search_pass == 1 and cfg["retry_enabled"]:
                update_track(track_id, status="retry_wait", **{"pass": 2}, candidates=candidates, **timing(),
                             result=f"{summary} · {detail} · повтор до {cfg['retry_seconds']} с, порог {cfg['retry_match_threshold']}%")
            else:
                update_track(track_id, status="not_found", candidates=candidates, **timing(), result=f"{summary} · {detail}")
            return
        update_track(track_id, status="found", candidates=candidates, **candidate_fields(best), **timing(),
                     result=f"{summary} · совпадение {best['score']:.0%} (порог {threshold}%)")
        if track["download_enabled"]:
            schedule_download(track_id)
    except Exception as exc:
        log.exception("Search failed for %s", track_id)
        update_track(track_id, status="error", error=str(exc)[:400], search_started_at=None, search_id=None)
    finally:
        with state.lock:
            state.active -= 1
        state.queue_event.set()


def claim_tracks():
    """Выбрать треки на свободные места и пометить их занятыми."""
    cfg = settings()
    with state.lock:
        with connect() as db:
                db.execute("""UPDATE tracks AS retry SET status='retry_queued'
                    WHERE retry.status='retry_wait' AND NOT EXISTS (
                        SELECT 1 FROM tracks AS primary_track
                        WHERE primary_track.batch_id=retry.batch_id AND primary_track.pass=1
                          AND primary_track.status IN ('queued','claimed','searching'))""")
                db.execute("""UPDATE tracks AS retry SET status='sequential_queued'
                    WHERE retry.status='error_queued' AND NOT EXISTS (
                        SELECT 1 FROM tracks AS retry_track
                        WHERE retry_track.batch_id=retry.batch_id AND retry_track.pass=2
                          AND retry_track.status IN ('retry_wait','retry_queued','claimed','retrying'))""")
                running = db.execute(f"SELECT COUNT(*) FROM tracks WHERE status IN {sql_list(RUNNING_SEARCHES)}").fetchone()[0]
                slots = max(0, cfg["concurrency"] - running)
                rows = []
                if slots:
                    primary_count = db.execute("SELECT COUNT(*) FROM tracks WHERE status='queued' AND pass=1").fetchone()[0]
                    if primary_count:
                        effective_limit = cfg["concurrency"]
                        queued = db.execute("SELECT id,batch_id FROM tracks WHERE status='queued' AND pass=1 ORDER BY created LIMIT ?", (slots + 5,)).fetchall()
                        if cfg["burst_searches"] and cfg["concurrency"] <= 5 and queued:
                            batch_id = queued[0]["batch_id"]
                            first_five_open = db.execute("""SELECT COUNT(*) FROM (
                                SELECT status FROM tracks WHERE batch_id=? AND pass=1 ORDER BY created LIMIT 5
                            ) WHERE status IN ('queued','claimed','searching')""", (batch_id,)).fetchone()[0]
                            if first_five_open:
                                effective_limit = 5
                                rows = db.execute("SELECT id FROM tracks WHERE status='queued' AND pass=1 AND batch_id=? ORDER BY created LIMIT ?", (batch_id, max(0, effective_limit-running))).fetchall()
                        if not rows:
                            rows = db.execute("SELECT id FROM tracks WHERE status='queued' AND pass=1 ORDER BY created LIMIT ?", (max(0, effective_limit-running),)).fetchall()
                    else:
                        rows = db.execute("SELECT id FROM tracks WHERE status='retry_queued' AND pass=2 ORDER BY created LIMIT ?", (slots,)).fetchall()
                        if not rows and running == 0:
                            rows = db.execute("SELECT id FROM tracks WHERE status='sequential_queued' AND pass=3 ORDER BY created LIMIT 1").fetchall()
                for row in rows:
                    db.execute("UPDATE tracks SET status='claimed',updated=? WHERE id=?", (time.time(), row["id"]))
    return [row["id"] for row in rows]


def scheduler():
    while True:
        state.queue_event.wait()
        with state.lock:
            state.scheduler_last_cycle_at = time.time()
        state.queue_event.clear()
        try:
            while not state.pause_event.is_set():
                track_ids = claim_tracks()
                if not track_ids:
                    break
                for track_id in track_ids:
                    state.pool.submit(process_track, track_id)
            with state.lock:
                state.scheduler_last_error = state.scheduler_last_error_at = None
        except Exception as exc:
            with state.lock:
                state.scheduler_last_error = str(exc)[:500]
                state.scheduler_last_error_at = time.time()
            log.exception("Scheduler error: %s", exc)
