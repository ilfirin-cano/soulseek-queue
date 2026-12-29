"""Поиски в slskd и планировщик очереди."""
import json
import logging
import time
import uuid

from . import state
from .config import DOWNLOADS_PLAYLIST_ID, RUNNING_SEARCHES, REQUEST_PLAYLIST_ID, WAVE_PLAYLIST_ID, sql_any, sql_list
from .db import connect, get_track, settings, update_track
from .downloads import candidate_fields, start_download
from .matching import choose_file, confident_file, quick_options, rank_files
from .slskd import api_request, search_budget, search_responses, stop_search

log = logging.getLogger("soulqueue")
WAITING_STATUS = {1: "queued", 2: "retry_queued", 3: "sequential_queued"}
RUNNING_STATUS = {1: "searching", 2: "retrying", 3: "sequential_searching"}
KEPT_CANDIDATES = 20
FIRST_TRACKS = 5
# Через сколько секунд планировщику проснуться, если поиски придержаны ограничением частоты.
budget_wait = None


def _stopped_since(epoch):
    with state.lock:
        return state.stop_epoch != epoch


def kept_files(ranked):
    """Лучшие файлы и несколько быстрых сжатых: они нужны для начала «Моей волны», но могли не попасть в лучшие."""
    kept = ranked[:KEPT_CANDIDATES]
    return kept + [item for item in quick_options(ranked, 0)[:5] if item not in kept]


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

        try:
            excluded = json.loads(track["download_attempted_sources"] or "[]")
        except (TypeError, ValueError):
            excluded = []

        def search(quick):
            """Один поиск в slskd; None — трек удалён из очереди."""
            search_id = str(uuid.uuid4())
            api_request("POST", "/searches", json={
                "id": search_id, "searchText": track["query"], "searchTimeout": duration * 1000,
                "responseLimit": 100, "fileLimit": 1000,
            })
            kept = update_track(track_id, search_id=search_id)
            if not kept or _stopped_since(epoch):
                stop_search(search_id)
            return search_responses(search_id, duration, quick) if kept else None

        try:
            # Не найденное с первого раза ищем долго; быстрый поиск уже ничего не дал.
            found = search(quick=cfg["fast_search"] and (not repeated or bool(track["download_retry_count"])))
            if not found:
                return
            responses, search_state, early = found
            ranked = rank_files(responses, track["title"], excluded, cfg["prefer_mp3"])
            best = confident_file(ranked, threshold / 100) if early else None
            if early and not best and not _stopped_since(epoch):
                update_track(track_id, search_id=None, result="Точного файла у свободного пира пока нет · полный поиск")
                while not _stopped_since(epoch) and (wait := search_budget.take(urgent=True)):
                    time.sleep(min(1, wait))
                if not _stopped_since(epoch):
                    found = search(quick=False)
                    if not found:
                        return
                    users = {peer.get("username") for peer in found[0] if isinstance(peer, dict)}
                    responses = [*found[0], *(peer for peer in responses
                                              if isinstance(peer, dict) and peer.get("username") not in users)]
                    search_state = found[1]
                    ranked = rank_files(responses, track["title"], excluded, cfg["prefer_mp3"])
        except Exception as exc:
            if _stopped_since(epoch):
                back_to_queue()
            elif state.slskd_error:
                # Виновата связь, а не трек: попытка не тратится, поиск повторится, когда slskd ответит.
                update_track(track_id, status=WAITING_STATUS[search_pass], **timing(),
                             result=f"{state.slskd_error} · поиск продолжится, когда связь вернётся")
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

        best = best or choose_file(ranked, threshold / 100)
        candidates = json.dumps(kept_files(ranked), ensure_ascii=False)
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
            start_download(track_id)
    except Exception as exc:
        log.exception("Search failed for %s", track_id)
        update_track(track_id, status="error", error=str(exc)[:400], search_started_at=None, search_id=None)
    finally:
        with state.lock:
            state.active -= 1
        state.queue_event.set()


def claim_tracks():
    """Выбрать треки на свободные места и пометить их занятыми."""
    global budget_wait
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
                # Трек, заказанный в поиске плеера, ждут прямо сейчас, поэтому он первый. Волны идут раньше остальной очереди,
                # запрошенная — раньше «Моей», а новая — раньше прежней.
                ready = db.execute(f"""SELECT id,batch_id,pass,CASE WHEN {sql_any("playlist_id", REQUEST_PLAYLIST_ID)} THEN 2
                        WHEN {sql_any("playlist_id", WAVE_PLAYLIST_ID)} THEN 1
                        WHEN id IN (SELECT track_id FROM wave_portion_items WHERE {sql_any("portion_id", DOWNLOADS_PLAYLIST_ID)}) THEN 3 ELSE 0 END AS wave FROM tracks
                    WHERE (status='queued' AND pass=1) OR (status='retry_queued' AND pass=2)
                    ORDER BY wave DESC, pass, CASE WHEN {sql_any("playlist_id", REQUEST_PLAYLIST_ID, WAVE_PLAYLIST_ID)} THEN -created ELSE created END, rowid
                    LIMIT 40""").fetchall()

                def first_tracks(batch_id):
                    return [row["id"] for row in db.execute(
                        "SELECT id FROM tracks WHERE batch_id=? ORDER BY created,rowid LIMIT ?", (batch_id, FIRST_TRACKS))]

                rows = []
                if ready and cfg["burst_searches"] and cfg["concurrency"] <= FIRST_TRACKS and ready[0]["pass"] == 1:
                    first = first_tracks(ready[0]["batch_id"])
                    rows = [row for row in ready if row["pass"] == 1 and row["id"] in first][:max(0, FIRST_TRACKS - running)]
                rows = rows or ready[:max(0, cfg["concurrency"] - running)]
                if not ready and running == 0:
                    rows = db.execute("SELECT id,batch_id,pass FROM tracks WHERE status='sequential_queued' AND pass=3 ORDER BY created LIMIT 1").fetchall()
                claimed, budget_wait, state.search_resume_at = [], None, None
                for row in rows:
                    wait = search_budget.take(urgent=row["pass"] == 1 and row["id"] in first_tracks(row["batch_id"]))
                    if wait:
                        budget_wait, state.search_resume_at = wait, time.time() + wait
                        break
                    db.execute("UPDATE tracks SET status='claimed',updated=? WHERE id=?", (time.time(), row["id"]))
                    claimed.append(row["id"])
    return claimed


def scheduler():
    while True:
        state.queue_event.wait(budget_wait)
        with state.lock:
            state.scheduler_last_cycle_at = time.time()
        state.queue_event.clear()
        try:
            # Без slskd поиски не начинаются; о возвращении связи сообщит api_request.
            while not state.pause_event.is_set() and not state.slskd_error:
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
