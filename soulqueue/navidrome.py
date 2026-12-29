"""Подключение к Navidrome и обновление его библиотеки."""
import hashlib
import logging
import random
import threading
import time
import unicodedata
import uuid
from concurrent.futures import ThreadPoolExecutor

import requests

from . import state
from .config import NAVIDROME_PASSWORD, NAVIDROME_SCAN_TARGETS, NAVIDROME_URL, NAVIDROME_USERNAME
from .db import connect, person, settings

log = logging.getLogger("soulqueue")
NEW_SONGS = 200     # среди стольких последних песен библиотеки ищутся только что скачанные


def connection():
    """Адрес, имя и пароль: сохранённые в интерфейсе либо из переменных окружения. У каждого человека свой вход."""
    cfg = settings()
    if cfg["navidrome_url"]:
        access = cfg["navidrome_url"], cfg["navidrome_username"], cfg["navidrome_password"]
    else:
        access = NAVIDROME_URL, NAVIDROME_USERNAME, NAVIDROME_PASSWORD
    if not person.get():
        return access
    with connect() as db:
        row = db.execute("SELECT username,password FROM people WHERE id=?", (person.get(),)).fetchone()
    return (access[0], row["username"], row["password"]) if row else (access[0], "", "")


def enabled():
    """Подключение можно временно выключить, не стирая его."""
    return settings()["navidrome_enabled"] == "true"


def configured():
    return enabled() and all(connection())


def request_scan():
    if configured():
        state.navidrome_scan_event.set()


def navidrome_call(method, wait_seconds=15, access=None, **params):
    url, username, password = access or connection()
    salt = uuid.uuid4().hex
    token = hashlib.md5((password + salt).encode("utf-8")).hexdigest()
    try:
        response = requests.get(
            f"{url}/rest/{method}.view",
            params={"u": username, "t": token, "s": salt,
                    "v": "1.16.1", "c": "soulseek-queue", "f": "json", **params},
            timeout=wait_seconds,
        )
        response.raise_for_status()
        payload = response.json().get("subsonic-response", {})
    except requests.Timeout as exc:
        raise RuntimeError("Navidrome не отвечает") from exc
    except requests.HTTPError as exc:
        raise RuntimeError(f"Navidrome ответил ошибкой HTTP {exc.response.status_code}") from exc
    except requests.ConnectionError as exc:
        raise RuntimeError("Нет соединения с Navidrome") from exc
    except (requests.RequestException, ValueError, AttributeError) as exc:
        # Текст исходной ошибки не показываем: в нём бывает адрес с данными входа.
        raise RuntimeError("По этому адресу отвечает не Navidrome") from exc
    if payload.get("status") != "ok":
        error = payload.get("error", {})
        if error.get("code") == 40:
            raise RuntimeError("Navidrome не принял имя или пароль")
        raise RuntimeError(f"Navidrome {method}: {error.get('message', payload.get('status', 'unknown error'))}")
    return payload


# Входы в собственный API Navidrome: он ограничивает их число, поэтому один токен служит многим запросам.
sessions, session_lock = {}, threading.Lock()


def _native_request(method, url, **kwargs):
    try:
        response = requests.request(method, url, timeout=8, **kwargs)
        if response.status_code == 401:
            raise PermissionError
        response.raise_for_status()
        return response.json()
    except requests.Timeout as exc:
        raise RuntimeError("Navidrome не отвечает") from exc
    except requests.HTTPError as exc:
        raise RuntimeError(f"Navidrome ответил ошибкой HTTP {exc.response.status_code}") from exc
    except requests.ConnectionError as exc:
        raise RuntimeError("Нет соединения с Navidrome") from exc
    except (requests.RequestException, ValueError) as exc:
        raise RuntimeError("Navidrome не отдал данные") from exc


def log_in(access):
    """Войти в Navidrome, запомнить токен и вернуть ответ: token, id, isAdmin."""
    url, username, password = access
    try:
        found = _native_request("POST", f"{url}/auth/login", json={"username": username, "password": password})
    except PermissionError as exc:
        raise RuntimeError("Navidrome не принял имя или пароль") from exc
    if not isinstance(found, dict) or not found.get("token"):
        raise RuntimeError("Navidrome не отдал данные")
    sessions[access] = found["token"]
    return found


def native_call(method, path, access=None, **kwargs):
    """Запрос к собственному API Navidrome: в Subsonic API нет ни сортировки по прослушиваниям, ни настоящих путей, ни смены владельца."""
    access = access or connection()

    def token(refused=None):
        with session_lock:
            if sessions.get(access) in (None, refused):
                return log_in(access)["token"]
            return sessions[access]

    def call(value):
        return _native_request(method, f"{access[0]}/api/{path}", headers={"X-ND-Authorization": f"Bearer {value}"}, **kwargs)

    value = token()
    try:
        return call(value)
    except PermissionError:
        try:
            return call(token(refused=value))  # Токен устарел.
        except PermissionError as exc:
            raise RuntimeError("Navidrome не принял имя или пароль") from exc


def native_songs(access=None, **params):
    return native_call("GET", "song", access, params=params)


def played_songs(count):
    """Самые частые и недавно прослушанные песни, до count тех и других."""
    access = connection()   # Потоки ниже не знают, для кого идёт работа.

    def songs(order):
        return native_songs(access, _sort=order, _order="DESC", _start=0, _end=count)

    with ThreadPoolExecutor(2) as pool:
        found = {song["id"]: song for page in pool.map(songs, ("playCount", "playDate")) for song in page}
    return [song for song in found.values() if song.get("playCount")]


def last_played(count):
    """Недавно прослушанные песни, последние сверху."""
    return native_songs(_sort="playDate", _order="DESC", _start=0, _end=count)


def song(song_id):
    """(исполнитель, название) песни по её номеру."""
    found = navidrome_call("getSong", wait_seconds=8, id=song_id).get("song") or {}
    return found.get("artist") or "", found.get("title") or ""


def _plain(path):
    return "/" + unicodedata.normalize("NFC", str(path or "").replace("\\", "/")).strip("/")


def same_path(song_path, path):
    """Тот ли это файл: папка плейлистов может лежать в библиотеке Navidrome глубже, поэтому сверяется конец пути."""
    return _plain(song_path).endswith(_plain(path))


def songs_by_path(paths):
    """Номера песен по путям файлов: {путь от папки плейлистов: название} → {путь: номер}.

    Сравниваются пути, а не теги: у файлов из Soulseek теги бывают неверными.
    """
    found = {}

    def match(songs):
        for song in songs:
            for path in paths:
                if path not in found and not song.get("missing") and same_path(song.get("path"), path):
                    found[path] = song["id"]

    match(native_songs(_sort="createdAt", _order="DESC", _start=0, _end=NEW_SONGS))
    left = [path for path in paths if path not in found and paths[path]]
    # Файл мог попасть в библиотеку давно: тогда среди новых его нет. За раз ищется несколько, остальные — в следующий.
    for path in random.sample(left, min(5, len(left))):
        if path not in found:
            match(native_songs(title=paths[path], _sort="createdAt", _order="DESC", _start=0, _end=100))
    return found


def check_connection():
    """Обновить состояние подключения для индикатора: off, ok или bad."""
    if not configured():
        state.navidrome_status = {"state": "off", "error": None}
        return
    try:
        navidrome_call("ping", wait_seconds=8)
        state.navidrome_status = {"state": "ok", "error": None}
    except RuntimeError as exc:
        state.navidrome_status = {"state": "bad", "error": str(exc)}


def navidrome_scan_monitor():
    from . import people  # Он сам пользуется этим модулем.
    while True:
        state.navidrome_scan_event.wait()
        state.navidrome_scan_event.clear()
        try:
            while navidrome_call("getScanStatus").get("scanStatus", {}).get("scanning"):
                time.sleep(0.5)
            navidrome_call("startScan", **({"target": NAVIDROME_SCAN_TARGETS} if NAVIDROME_SCAN_TARGETS else {}))
            while navidrome_call("getScanStatus").get("scanStatus", {}).get("scanning"):
                time.sleep(0.5)
            people.hand_over()
        except Exception as exc:
            log.warning("Could not refresh Navidrome after playlist update: %s", exc)
