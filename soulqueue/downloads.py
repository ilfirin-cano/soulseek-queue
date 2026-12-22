"""Передача файлов в slskd, наблюдение за загрузками и смена источника."""
import json
import logging
import time

import requests

from . import state
from .config import DOWNLOADING, FINISHED, MAX_MOVE_ATTEMPTS, DOWNLOAD_DESTINATION_PATH, SLSKD_DOWNLOADS_PATH
from .db import connect, get_track, settings, update_track
from .files import find_completed_file, move_completed_file
from .playlists import sync_navidrome_playlist
from .slskd import api_request, cancel_transfer, flatten_transfer_files, quote, same_file

log = logging.getLogger("soulqueue")
# Сколько ждать, прежде чем заново передать файл в slskd или признать передачу пропавшей.
RESUBMIT_SECONDS = 20
MISSING_SECONDS = 120
FAILED_STATES = ("failed", "errored", "cancelled", "timedout", "rejected", "aborted")
missing_since = {}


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


def submit_enqueue(track_id):
    with state.enqueuing_lock:
        if track_id in state.enqueuing:
            return
        state.enqueuing.add(track_id)
    state.download_pool.submit(enqueue_download, track_id)


def schedule_download(track_id, candidate=None, allowed=("found", "download_error")):
    """Начать скачивание выбранного источника (или candidate, если пользователь указал другой)."""
    values = candidate_fields(candidate) if candidate else {}
    if not update_track(track_id, only_status=allowed, status="download_queuing", download_enabled=1,
                        download_id=None, download_state=None, download_state_since=None, download_percent=None,
                        download_requested_at=time.time(), error=None, result="Передача в slskd", **values):
        return False
    submit_enqueue(track_id)
    return True


def recover_download(track, transfer, reason, cancel=True):
    """Отменить неудачный источник и отправить трек на поиск другого."""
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
    if retries >= cfg["download_max_retries"]:
        update_track(track["id"], **guard, status="download_error", download_state="Recovery limit reached",
                     download_percent=None,
                     result=f"Скачивание остановлено после {retries} повторов · {reason}", error=reason)
        return False
    try:
        attempted = json.loads(track["download_attempted_sources"] or "[]")
    except (TypeError, ValueError):
        attempted = []
    attempted.append([track["username"] or "", str(track["filename"] or "").replace("\\", "/")])
    next_pass = 2 if retries == 0 else 3
    if not update_track(track["id"], **guard, status="retry_queued" if next_pass == 2 else "sequential_queued",
                        **{"pass": next_pass}, download_id=None, download_requested_at=None, download_state=None,
                        download_state_since=None, download_percent=None,
                        download_attempted_sources=json.dumps(attempted, ensure_ascii=False),
                        download_retry_count=retries + 1,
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


def poll_transfers():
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
        if time.time() - track["updated"] >= min(3600, 5 * 2 ** min(track["move_attempts"], 10)):
            moved = bool(move_completed_file(track)) or moved
    if moved:
        sync_navidrome_playlist()


def move_monitor():
    while True:
        try:
            move_pending_files()
        except Exception as exc:
            log.warning("Moving completed files failed: %s", exc)
        time.sleep(5)


def retry_track(track_id, query=None):
    """Начать поиск трека заново, при необходимости с другим запросом."""
    values = {"title": query, "query": query} if query else {}
    now = time.time()
    done = update_track(track_id, only_status=FINISHED, status="queued", **{"pass": 1}, batch_id=f"retry-{track_id}-{now}",
                        search_id=None, username=None, filename=None, filesize=0, bitrate=None, candidates="[]",
                        local_path=None, move_attempts=0, download_enabled=1, download_id=None, download_state=None,
                        download_state_since=None, download_requested_at=None, download_percent=None,
                        download_attempted_sources="[]", download_retry_count=0, first_pass_seconds=None,
                        search_seconds_total=0, search_started_at=None, error=None, result=None, **values)
    if done:
        state.queue_event.set()
    return done
