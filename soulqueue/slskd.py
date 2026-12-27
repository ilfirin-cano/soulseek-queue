"""Клиент slskd."""
import contextlib
import json
import logging
import random
import threading
import time

import requests

from . import state
from .config import SEARCH_LIMIT, SEARCH_LIMIT_SECONDS
from .db import settings

log = logging.getLogger("soulqueue")
search_post_lock = threading.Lock()
# Передача файла ждёт ответа пира; slskd принимает две таких просьбы сразу, и одна медленная не держит остальные.
download_post_lock = threading.BoundedSemaphore(2)
# Когда при быстром поиске хватит ждать: столько ответов или столько секунд без новых.
ENOUGH_RESPONSES = 30
QUIET_SECONDS = 3
STOP_SECONDS = 15
QUEUE_SECONDS = 600


def quote(value):
    return requests.utils.quote(str(value or ""), safe="")


def same_file(left, right):
    return str(left or "").replace("\\", "/").casefold() == str(right or "").replace("\\", "/").casefold()


def api_request(method, path, **kwargs):
    cfg = settings()
    headers = {"X-API-Key": cfg["api_key"]} if cfg["api_key"] else {}
    method = method.upper()
    if method == "POST" and path == "/searches":
        operation_lock = search_post_lock
    elif method == "POST" and path.startswith("/transfers/downloads/"):
        operation_lock = download_post_lock
    else:
        operation_lock = contextlib.nullcontext()
    with operation_lock:
        for attempt in range(9):
            try:
                response = requests.request(method, cfg["slskd_url"] + "/api/v0" + path,
                                           headers=headers, timeout=30, **kwargs)
            except (requests.ConnectionError, requests.Timeout):
                state.slskd_error, state.slskd_checked = "slskd недоступен", True
                raise
            before, state.slskd_error = state.slskd_error, "slskd отклонил API-ключ" if response.status_code in (401, 403) else None
            if before and not state.slskd_error:
                state.queue_event.set()  # Связь вернулась: отложенные поиски можно продолжать.
            state.slskd_checked = True
            if response.status_code == 429 and attempt < 8:
                retry_after = response.headers.get("Retry-After")
                try:
                    delay = float(retry_after) if retry_after else min(20, 0.5 * (2 ** attempt))
                except ValueError:
                    delay = min(20, 0.5 * (2 ** attempt))
                response.close()
                time.sleep(max(0.25, delay) + random.uniform(0, 0.25))
                continue
            response.raise_for_status()
            return response.json() if response.content else None


def check_connection():
    """Спросить slskd, даже если искать и качать нечего: иначе о потере связи узнали бы только при поиске."""
    try:
        api_request("GET", "/application")
    except requests.RequestException:
        pass  # Недоступность и отказ по ключу api_request уже записал в state.


def _collected(search_id, search):
    """Ответы завершённого поиска: slskd сохраняет их чуть позже, чем меняет состояние, вместе с endedAt."""
    if "endedAt" not in search:
        time.sleep(1)
    else:
        for _ in range(8):
            if search.get("endedAt"):
                break
            time.sleep(0.25)
            search = api_request("GET", f"/searches/{search_id}") or {}
    responses = api_request("GET", f"/searches/{search_id}/responses")
    if isinstance(responses, dict):
        responses = responses.get("responses", responses.get("items", responses.get("data", [])))
    return responses or []


def search_responses(search_id, duration, quick=False):
    """Дождаться поиска; вернуть (ответы, состояние, остановлен ли раньше срока).

    slskd отдаёт ответы только у завершённого поиска, но их число видно сразу. При quick поиск
    останавливается, когда ответов достаточно или новые перестали приходить.
    """
    started = changed = time.monotonic()
    deadline = started + duration + 60
    count, early, stopping = 0, False, False
    while True:
        search = api_request("GET", f"/searches/{search_id}") or {}
        last_state = str(search.get("state", "unknown"))
        normalized = last_state.casefold()
        if "completed" in normalized or "failed" in normalized or "cancelled" in normalized:
            return _collected(search_id, search), last_state, early
        now = time.monotonic()
        if ("queued" in normalized or "requested" in normalized) and not stopping and now - started < QUEUE_SECONDS:
            # Поиск ещё не отправлен в сеть: это ожидание внутри slskd, а не зависание.
            deadline = now + duration + 60
        received = search.get("responseCount") or 0
        if received != count:
            count, changed = received, now
        if now >= deadline:
            if stopping:
                raise TimeoutError(f"slskd did not finish search within {round(now - started)}s (state: {last_state})")
            stop_search(search_id)
            stopping, deadline = True, now + STOP_SECONDS
        elif quick and not stopping and count and (count >= ENOUGH_RESPONSES or now - changed >= QUIET_SECONDS):
            stop_search(search_id)
            early, stopping, deadline = True, True, now + STOP_SECONDS
        time.sleep(0.25 if stopping else 0.5)


class SearchBudget:
    """Сколько поисков можно начать, чтобы сервер Soulseek не заблокировал за частые запросы."""

    def __init__(self, limit, seconds):
        self.limit, self.seconds = limit, seconds
        # Запас для первых треков нового списка: длинная очередь его не занимает.
        self.common_limit = max(1, limit - min(5, limit // 4))
        self.times, self.lock = [], threading.Lock()

    def take(self, urgent=False):
        """Занять место для поиска. Вернуть 0 или число секунд, через которое стоит повторить."""
        if self.limit <= 0:
            return 0
        now = time.monotonic()
        with self.lock:
            self.times = [moment for moment in self.times if now - moment < self.seconds]
            limit = self.limit if urgent else self.common_limit
            if len(self.times) < limit:
                self.times.append(now)
                return 0
            return max(0.1, self.times[len(self.times) - limit] + self.seconds - now)


search_budget = SearchBudget(SEARCH_LIMIT, SEARCH_LIMIT_SECONDS)


def flatten_transfer_files(value, username=None):
    files = []
    if isinstance(value, list):
        for item in value:
            files.extend(flatten_transfer_files(item, username))
    elif isinstance(value, dict):
        current_username = value.get("username", username)
        if value.get("filename") and value.get("state"):
            item = dict(value)
            item["username"] = current_username
            files.append(item)
        else:
            for child in value.values():
                if isinstance(child, (dict, list)):
                    files.extend(flatten_transfer_files(child, current_username))
    return files


def stop_search(search_id):
    try:
        api_request("PUT", f"/searches/{search_id}")
    except requests.RequestException as exc:
        log.warning("Could not stop slskd search %s: %s", search_id, exc)


def cancel_transfer(username, filename, download_id=None):
    """Отменить передачу и убрать её из списка slskd; отсутствие передачи — не ошибка."""
    if not download_id:
        transfers = flatten_transfer_files(api_request("GET", "/transfers/downloads"))
        ids = [item.get("id") for item in transfers
               if str(item.get("username", "")).casefold() == str(username or "").casefold()
               and same_file(item.get("filename"), filename) and "completed" not in str(item.get("state")).casefold()]
    else:
        ids = [download_id]
    for transfer_id in filter(None, ids):
        try:
            api_request("DELETE", f"/transfers/downloads/{quote(username)}/{quote(transfer_id)}", params={"remove": "true"})
        except requests.HTTPError as exc:
            if exc.response is None or exc.response.status_code != 404:
                raise


def cancel_race(row):
    """Отменить второй источник, если он уже передан в slskd (ещё не переданный отменит себя сам)."""
    race = json.loads(row["race"] or "null")
    if race and race.get("id"):
        try:
            cancel_transfer(race["username"], race["filename"], race["id"])
        except requests.RequestException as exc:
            log.warning("Could not cancel second source %s: %s", race["filename"], exc)


def abandon(rows):
    """Остановить в slskd поиски и передачи записей, удалённых из очереди."""
    for row in rows:
        cancel_race(row)
        if row["status"] in ("searching", "retrying", "sequential_searching") and row["search_id"]:
            stop_search(row["search_id"])
        elif row["status"] in ("download_queued", "downloading"):
            try:
                cancel_transfer(row["username"], row["filename"], row["download_id"])
            except requests.RequestException as exc:
                log.warning("Could not cancel slskd transfer %s: %s", row["filename"], exc)
