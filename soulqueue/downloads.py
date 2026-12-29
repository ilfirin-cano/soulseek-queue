"""Передача файлов в slskd, наблюдение за загрузками и смена источника."""
import json
import logging
import threading
import time

import requests

from . import state
from .config import (DOWNLOAD_DESTINATION_PATH, DOWNLOADING, FINISHED, MAX_MOVE_ATTEMPTS, SLSKD_DOWNLOADS_PATH,
                     REQUEST_PLAYLIST_ID, WAVE_PLAYLIST_ID, is_wave, sql_any, sql_list)
from .db import connect, get_track, settings, update_track
from .files import find_completed_file, move_completed_file
from .matching import download_seconds, is_lossless, quick_file, quick_options, spare_file
from .playlists import sync_navidrome_playlist
from .slskd import api_request, cancel_race, cancel_transfer, flatten_transfer_files, quote, same_file

log = logging.getLogger("soulqueue")
# Сколько ждать, прежде чем заново передать файл в slskd или признать передачу пропавшей.
RESUBMIT_SECONDS = 20
MISSING_SECONDS = 120
QUICK_MOVE_ATTEMPTS = 5
FAILED_STATES = ("failed", "errored", "cancelled", "timedout", "rejected", "aborted")
missing_since = {}
start_lock = threading.Lock()
# Пока не готовы первые READY_TRACKS треков «Моей волны», берутся сжатые файлы и качается не больше
# START_DOWNLOADS сразу: иначе остальной список отнимает у первых треков канал.
READY_TRACKS = 5
START_DOWNLOADS = 6
# Столько первых треков запрашивается сразу у двух пиров.
RACE_TRACKS = 3
# Начавшаяся передача считается слишком медленной, если за SLOW_AFTER секунд скорость ниже
# SLOW_SPEED байт/с и до конца остаётся больше SLOW_REMAINING секунд.
SLOW_AFTER, SLOW_SPEED, SLOW_REMAINING = 15, 50_000, 120


def source_of(track):
    return track["username"], track["filename"]


def candidate_fields(candidate):
    return {"username": candidate["username"], "filename": candidate["filename"],
            "filesize": candidate["size"], "bitrate": candidate["bitrate"]}


def enqueue_download(track_id):
    try:
        track = get_track(track_id)
        if not track or track["status"] != "download_queuing":
            return
        try:
            payload = api_request("POST", f"/transfers/downloads/{quote(track['username'])}",
                                  json=[{"filename": track["filename"], "size": track["filesize"] or 0}])
            if isinstance(payload, dict) and payload.get("failed") and not payload.get("enqueued"):
                raise RuntimeError("пир не принял файл")
        except (requests.ConnectionError, requests.Timeout) as exc:
            # Виноват не источник: запись остаётся в download_queuing, монитор повторит передачу.
            update_track(track_id, only_status=("download_queuing",), only_source=source_of(track),
                         result=f"slskd недоступен · передача будет повторена: {str(exc)[:200]}")
            return
        except Exception as exc:
            reason = f"не удалось передать файл в slskd: {str(exc)[:300]}"
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            if status_code in (401, 403):
                update_track(track_id, only_status=("download_queuing",), only_source=source_of(track),
                             status="download_error", download_state="Error",
                             result="slskd отклонил API-ключ · проверьте настройки", error=reason[:400])
            else:
                recover_download(track, {}, reason, cancel=False)
            return
        download_id = next((item.get("id") for item in flatten_transfer_files(payload, track["username"])
                            if same_file(item.get("filename"), track["filename"])), None)
        saved = update_track(track_id, only_status=("download_queuing",), only_source=source_of(track),
                             status="download_queued", download_id=download_id, download_state="Queued",
                             download_requested_at=time.time(), download_state_since=None,
                             result="Передано в slskd · ожидание загрузки", error=None)
        fresh = None if saved else get_track(track_id)
        # Монитор мог первым увидеть эту же передачу; отменяем её, только если трек удалён или сменил файл.
        if not saved and (not fresh or source_of(fresh) != source_of(track)):
            cancel_transfer(track["username"], track["filename"], download_id)
    except Exception as exc:
        log.warning("Could not enqueue download %s: %s", track_id, exc)
    finally:
        with state.enqueuing_lock:
            state.enqueuing.discard(track_id)


def enqueue_race(track_id):
    """Попросить тот же трек у второго пира: останется тот, кто начнёт передачу первым."""
    try:
        track = get_track(track_id)
        waiting = track["race"] if track else None
        if not waiting:
            return
        race = json.loads(waiting)
        download_id = None
        try:
            payload = api_request("POST", f"/transfers/downloads/{quote(race['username'])}",
                                  json=[{"filename": race["filename"], "size": race["size"]}])
            download_id = next((item.get("id") for item in flatten_transfer_files(payload, race["username"])
                                if same_file(item.get("filename"), race["filename"])), None)
        except requests.RequestException as exc:
            log.info("Second source refused %s: %s", race["filename"], exc)
        started = json.dumps({**race, "id": download_id, "requested": time.time()}, ensure_ascii=False) if download_id else None
        if not replace_race(track_id, waiting, started) and download_id:
            cancel_transfer(race["username"], race["filename"], download_id)
    except Exception as exc:
        log.warning("Could not enqueue second source for %s: %s", track_id, exc)


def replace_race(track_id, old, new):
    with connect() as db:
        return db.execute("UPDATE tracks SET race=? WHERE id=? AND race=?", (new, track_id, old)).rowcount > 0


def start_progress(track):
    """Сколько других треков того же списка скачано и сколько качается."""
    with connect() as db:
        return tuple(db.execute(f"""SELECT COALESCE(SUM(status='downloaded'),0), COALESCE(SUM(status IN {sql_list(DOWNLOADING)}),0)
            FROM tracks WHERE batch_id=? AND id<>?""", (track["batch_id"], track["id"])).fetchone())


def needs_quick_start(track, cfg):
    """Первые треки «Моей волны»: музыка должна зазвучать как можно раньше."""
    return cfg["fast_search"] and is_wave(track["playlist_id"]) and start_progress(track)[0] < READY_TRACKS


def start_download(track_id):
    """Начать скачивание найденного или придержать его, пока качаются первые треки «Моей волны»."""
    with start_lock:
        track, cfg = get_track(track_id), settings()
        if not track or track["status"] != "found":
            return False
        if needs_quick_start(track, cfg):
            ready, active = start_progress(track)
            if active >= START_DOWNLOADS:
                update_track(track_id, only_status=("found",), result="Найдено · скачивание начнётся после первых треков волны")
                return False
            # Самый быстрый файл выбирается только теперь: придержанные треки качаются уже по обычным правилам.
            ranked = parsed(track["candidates"])
            score = next((item["score"] for item in ranked if (item["username"], item["filename"]) == source_of(track)), 1)
            quick = quick_file(ranked, score - 0.05)
            race = None
            if quick and ready + active < RACE_TRACKS:
                # Гонку выигрывает тот, кто раньше начал, поэтому сжатый файл не соревнуется с большим FLAC.
                race = next((item for item in quick_options(ranked, quick["score"] - 0.05, (quick["username"],))
                             if is_lossless(quick["filename"]) or not is_lossless(item["filename"])), None)
            return schedule_download(track_id, quick, race=race)
        return schedule_download(track_id)


def release_held():
    """Начать придержанные скачивания, когда освободилось место или первые треки готовы."""
    with connect() as db:
        held = db.execute(f"""SELECT id FROM tracks WHERE status='found' AND download_enabled=1
            AND {sql_any("playlist_id", WAVE_PLAYLIST_ID, REQUEST_PLAYLIST_ID)} ORDER BY updated""").fetchall()
    for row in held:
        start_download(row["id"])


def submit_enqueue(track_id):
    with state.enqueuing_lock:
        if track_id in state.enqueuing:
            return
        state.enqueuing.add(track_id)
    state.download_pool.submit(enqueue_download, track_id)


def schedule_download(track_id, candidate=None, allowed=("found", "download_error"), race=None):
    """Начать скачивание выбранного источника (или candidate, если пользователь указал другой).

    race — второй источник, у которого файл запрашивается одновременно.
    """
    values = candidate_fields(candidate) if candidate else {}
    values["race"] = json.dumps(race, ensure_ascii=False) if race else None
    if not update_track(track_id, only_status=allowed, status="download_queuing", download_enabled=1,
                        download_id=None, download_state=None, download_state_since=None, download_percent=None,
                        download_requested_at=time.time(), error=None, result="Передача в slskd", **values):
        return False
    submit_enqueue(track_id)
    if race:
        state.download_pool.submit(enqueue_race, track_id)
    return True


def parsed(value):
    try:
        return json.loads(value or "[]")
    except (TypeError, ValueError):
        return []


def attempted_with(track, *sources):
    """Список уже испробованных источников вместе с текущим."""
    return [*parsed(track["download_attempted_sources"]),
            *([user or "", str(name or "").replace("\\", "/")] for user, name in (source_of(track), *sources))]


def spare_of(track, cfg):
    """Запасной источник из уже найденных или None. Последняя попытка остаётся для нового поиска."""
    if int(track["download_retry_count"] or 0) >= cfg["download_max_retries"] - 1:
        return None
    threshold = cfg["match_threshold"] if track["pass"] == 1 else cfg["retry_match_threshold"]
    race = json.loads(track["race"] or "null")
    attempted = attempted_with(track, *([(race["username"], race["filename"])] if race else []))
    return spare_file(parsed(track["candidates"]), source_of(track), attempted, threshold / 100, needs_quick_start(track, cfg))


def promote_race(track, race, reason):
    """Сделать второй источник основным."""
    return update_track(track["id"], only_status=DOWNLOADING, only_source=source_of(track), **candidate_fields(race),
                        status="download_queued", download_id=race["id"], download_requested_at=race["requested"],
                        download_state=None, download_state_since=None, download_percent=None, race=None, error=None,
                        download_attempted_sources=json.dumps(attempted_with(track), ensure_ascii=False), result=reason)


def settle_race(track, transfers):
    """Оставить того из двух пиров, кто начал передачу первым; вернуть свежую запись."""
    race = json.loads(track["race"] or "null")
    if not race or not race.get("id"):
        return track
    transfer = find_transfer(track, transfers)
    second = next((item for item in transfers if str(item.get("id")) == str(race["id"])), None)
    first_status = classify(str(transfer.get("state"))) if transfer else None
    second_status = classify(str(second.get("state"))) if second else None
    if first_status in ("downloading", "downloaded") or second_status == "download_error":
        if replace_race(track["id"], track["race"], None) and second_status != "download_error":
            state.cleanup_pool.submit(cancel_race, track)
    elif second_status in ("downloading", "downloaded") or (first_status == "download_error" and second_status):
        # Ещё не переданный основной источник отменит себя сам, увидев, что файл сменился.
        if promote_race(track, race, "Второй пир ответил быстрее") and transfer and first_status != "download_error":
            state.cleanup_pool.submit(cancel_transfer, track["username"], track["filename"], transfer.get("id"))
    else:
        return track
    return get_track(track["id"])


def recover_download(track, transfer, reason, cancel=True):
    """Отменить неудачный источник и взять запасной из уже найденных, а если их нет — искать заново."""
    guard = {"only_status": DOWNLOADING, "only_source": source_of(track)}
    if cancel:
        try:
            cancel_transfer(track["username"], track["filename"], transfer.get("id") or track["download_id"])
        except Exception as exc:
            update_track(track["id"], **guard, status="download_error", download_state="Recovery failed",
                         result=f"Автовосстановление не удалось · не отменена старая передача: {exc}", error=str(exc)[:400])
            return False
    cfg = settings()
    retries = int(track["download_retry_count"] or 0)
    race = json.loads(track["race"] or "null")
    if race and race.get("id") and time.time() - race["requested"] < cfg["download_stall_seconds"]:
        return promote_race(track, race, f"Переход ко второму пиру · {reason}")
    if race:
        state.cleanup_pool.submit(cancel_race, track)
    if retries >= cfg["download_max_retries"]:
        update_track(track["id"], **guard, status="download_error", download_state="Recovery limit reached",
                     download_percent=None, race=None,
                     result=f"Скачивание остановлено после {retries} повторов · {reason}", error=reason)
        return False
    attempted = json.dumps(attempted_with(track, *([(race["username"], race["filename"])] if race else [])), ensure_ascii=False)
    spare = spare_of(track, cfg)
    if spare:
        if not update_track(track["id"], **guard, **candidate_fields(spare), status="download_queuing", download_id=None,
                            download_requested_at=time.time(), download_state=None, download_state_since=None,
                            download_percent=None, download_attempted_sources=attempted, race=None,
                            download_retry_count=retries + 1, error=None,
                            result=f"Другой найденный источник ({retries + 1}/{cfg['download_max_retries']}) · {reason}"):
            return False
        submit_enqueue(track["id"])
        return True
    next_pass = 2 if retries == 0 or track["pass"] == 1 else 3
    if not update_track(track["id"], **guard, status="retry_queued" if next_pass == 2 else "sequential_queued",
                        **{"pass": next_pass}, download_id=None, download_requested_at=None, download_state=None,
                        download_state_since=None, download_percent=None,
                        download_attempted_sources=attempted, race=None, download_retry_count=retries + 1,
                        result=f"Повторный поиск другого источника ({retries + 1}/{cfg['download_max_retries']}) · {reason}",
                        error=None):
        return False
    state.queue_event.set()
    return True


def classify(transfer_state):
    normalized = transfer_state.casefold()
    if "completed" in normalized and "succeeded" in normalized:
        return "downloaded"
    if any(term in normalized for term in FAILED_STATES):
        return "download_error"
    if "inprogress" in normalized or "in progress" in normalized:
        return "downloading"
    return "download_queued"


def find_transfer(track, transfers):
    matches = [item for item in transfers
               if str(item.get("username", "")).casefold() == str(track["username"] or "").casefold()
               and same_file(item.get("filename"), track["filename"])]
    if track["download_id"]:
        matches = [item for item in matches if str(item.get("id")) == str(track["download_id"])]
    elif track["status"] == "download_queuing":
        # В списке могут остаться прежние завершённые передачи этого же файла.
        matches = [item for item in matches if classify(str(item.get("state"))) in ("download_queued", "downloading")]
    return matches[-1] if matches else None


def check_missing(track):
    """Передачи нет в slskd: файл уже готов, ещё не передан или передача потеряна."""
    now = time.time()
    if track["status"] == "download_queuing":
        if now - track["updated"] >= RESUBMIT_SECONDS:
            submit_enqueue(track["id"])
        return
    since = missing_since.setdefault(track["id"], now)
    if now - since < MISSING_SECONDS:
        return
    missing_since.pop(track["id"], None)
    if find_completed_file(track):
        if update_track(track["id"], only_status=DOWNLOADING, only_source=source_of(track),
                        status="downloaded", download_percent=None, result="Скачано"):
            move_completed_file(track)
        return
    recover_download(track, {}, "передача пропала из slskd", cancel=False)


def follow_transfer(track, transfer, cfg):
    transfer_state = str(transfer.get("state", "Unknown"))
    now = time.time()
    same_state = track["download_state"] == transfer_state
    state_since = (track["download_state_since"] if same_state else None) or now
    status = classify(transfer_state)
    percent = transfer.get("percentComplete", transfer.get("percent_complete"))
    percent = round(percent, 1) if isinstance(percent, (int, float)) else None
    if status == "download_error":
        recover_download(track, transfer, transfer_state, cancel=False)
        return
    if not update_track(track["id"], only_status=DOWNLOADING, only_source=source_of(track), status=status,
                        download_id=transfer.get("id"), download_state=transfer_state, download_state_since=state_since,
                        download_percent=percent if status == "downloading" else None, result=transfer_state, error=None):
        return
    if status == "downloaded":
        move_completed_file(track, transfer)
        if track["recommendation_id"]:
            sync_navidrome_playlist()
    elif transfer_state.casefold().startswith("queued, remotely"):
        if now - (track["download_requested_at"] or state_since) >= cfg["download_stall_seconds"]:
            recover_download(track, transfer, f"пир не начал передачу за {cfg['download_stall_seconds']} сек")
    elif status == "downloading" and cfg["fast_search"]:
        replace_slow(track, transfer, cfg, now - state_since)


def replace_slow(track, transfer, cfg, elapsed):
    """Сменить пира, если файл будет качаться слишком долго, а рядом есть заметно более быстрый."""
    received, size = transfer.get("bytesTransferred"), transfer.get("size") or track["filesize"]
    if elapsed < SLOW_AFTER or not isinstance(received, (int, float)) or not size:
        return
    speed = received / elapsed
    # Не больше двух замен: если медленный наш канал, перебор пиров не поможет.
    if speed >= SLOW_SPEED or (size - received) / max(speed, 1) <= SLOW_REMAINING or int(track["download_retry_count"] or 0) >= 2:
        return
    spare = spare_of(track, cfg)
    if (spare and (spare.get("speed") or 0) > max(SLOW_SPEED, speed * 3)
            and download_seconds(spare["size"], spare["speed"]) < (size - received) / max(speed, 1) / 2):
        recover_download(track, transfer, f"скорость {speed / 1000:.0f} КБ/с")


def poll_transfers():
    release_held()
    with connect() as db:
        marks = ",".join("?" for _ in DOWNLOADING)
        pending = db.execute(f"SELECT * FROM tracks WHERE status IN ({marks})", DOWNLOADING).fetchall()
    for track_id in set(missing_since) - {track["id"] for track in pending}:
        missing_since.pop(track_id, None)
    # Без загрузок опрос нужен только затем, чтобы заметить возвращение slskd.
    if not pending and not state.slskd_error:
        return
    cfg = settings()
    transfers = flatten_transfer_files(api_request("GET", "/transfers/downloads", params={"includeRemoved": "true"}))
    for track in pending:
        try:
            track = settle_race(track, transfers)
            if not track or track["status"] not in DOWNLOADING:
                continue
            transfer = find_transfer(track, transfers)
            if transfer:
                missing_since.pop(track["id"], None)
                follow_transfer(track, transfer, cfg)
            else:
                check_missing(track)
        except Exception as exc:
            log.warning("Could not process download %s: %s", track["id"], exc)


def transfer_monitor():
    while True:
        try:
            poll_transfers()
        except Exception as exc:
            log.warning("Download status polling failed: %s", exc)
        time.sleep(5 if state.slskd_error else 1)


def move_pending_files():
    """Повторить перенос готовых файлов с растущей паузой."""
    if not SLSKD_DOWNLOADS_PATH or not DOWNLOAD_DESTINATION_PATH:
        return
    with connect() as db:
        pending = db.execute("""SELECT * FROM tracks WHERE status='downloaded' AND move_attempts<?
            AND COALESCE(local_path,'')=''""", (MAX_MOVE_ATTEMPTS,)).fetchall()
    moved = False
    for track in pending:
        # slskd перекладывает готовый файл чуть позже, чем сообщает о завершении, поэтому сначала ждём недолго.
        attempts = track["move_attempts"]
        pause = 1 if attempts <= QUICK_MOVE_ATTEMPTS else min(3600, 5 * 2 ** min(attempts - QUICK_MOVE_ATTEMPTS, 10))
        if time.time() - track["updated"] >= pause:
            moved = bool(move_completed_file(track)) or moved
    if moved:
        sync_navidrome_playlist()


def move_monitor():
    while True:
        try:
            move_pending_files()
        except Exception as exc:
            log.warning("Moving completed files failed: %s", exc)
        time.sleep(1)


def retry_track(track_id, query=None):
    """Начать поиск трека заново, при необходимости с другим запросом."""
    values = {"title": query, "query": query} if query else {}
    now = time.time()
    done = update_track(track_id, only_status=FINISHED, status="queued", **{"pass": 1}, batch_id=f"retry-{track_id}-{now}",
                        search_id=None, username=None, filename=None, filesize=0, bitrate=None, candidates="[]",
                        local_path=None, move_attempts=0, download_id=None, download_state=None,
                        download_state_since=None, download_requested_at=None, download_percent=None,
                        download_attempted_sources="[]", download_retry_count=0, first_pass_seconds=None,
                        search_seconds_total=0, search_started_at=None, error=None, result=None, **values)
    if done:
        state.queue_event.set()
    return done
