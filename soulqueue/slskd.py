"""Клиент slskd."""
import contextlib
import logging
import random
import threading
import time

import requests

from . import state
from .db import settings

log = logging.getLogger("soulqueue")
search_post_lock = threading.Lock()
download_post_lock = threading.Lock()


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
                state.slskd_error = "slskd недоступен"
                raise
            state.slskd_error = "slskd отклонил API-ключ" if response.status_code in (401, 403) else None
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


def search_responses(search_id, duration):
    deadline = time.monotonic() + duration + 60
    last_state = "unknown"
    while time.monotonic() < deadline:
        search = api_request("GET", f"/searches/{search_id}") or {}
        last_state = str(search.get("state", "unknown"))
        normalized = last_state.casefold()
        if "completed" in normalized or "failed" in normalized or "cancelled" in normalized:
            time.sleep(1)
            responses = api_request("GET", f"/searches/{search_id}/responses")
            if isinstance(responses, dict):
                responses = responses.get("responses", responses.get("items", responses.get("data", [])))
            return responses or [], last_state
        time.sleep(1)
    raise TimeoutError(f"slskd did not finish search within {duration + 60}s (state: {last_state})")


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


def abandon(rows):
    """Остановить в slskd поиски и передачи записей, удалённых из очереди."""
    for row in rows:
        if row["status"] in ("searching", "retrying", "sequential_searching") and row["search_id"]:
            stop_search(row["search_id"])
        elif row["status"] in ("download_queued", "downloading"):
            try:
                cancel_transfer(row["username"], row["filename"], row["download_id"])
            except requests.RequestException as exc:
                log.warning("Could not cancel slskd transfer %s: %s", row["filename"], exc)
