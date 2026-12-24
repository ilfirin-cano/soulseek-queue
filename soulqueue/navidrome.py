"""Подключение к Navidrome и обновление его библиотеки."""
import hashlib
import logging
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import requests

from . import state
from .config import NAVIDROME_PASSWORD, NAVIDROME_SCAN_TARGETS, NAVIDROME_URL, NAVIDROME_USERNAME
from .db import settings

log = logging.getLogger("soulqueue")


def connection():
    """Адрес, имя и пароль: сохранённые в интерфейсе либо из переменных окружения."""
    cfg = settings()
    if cfg["navidrome_url"]:
        return cfg["navidrome_url"], cfg["navidrome_username"], cfg["navidrome_password"]
    return NAVIDROME_URL, NAVIDROME_USERNAME, NAVIDROME_PASSWORD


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


def played_songs(count):
    """Самые частые и недавно прослушанные песни, до count тех и других.

    В Subsonic API такого списка нет, только альбомы, поэтому запрос идёт к собственному API Navidrome.
    """
    url, username, password = connection()

    def ask(method, path, **kwargs):
        try:
            response = requests.request(method, f"{url}{path}", timeout=8, **kwargs)
            if response.status_code == 401:
                raise RuntimeError("Navidrome не принял имя или пароль")
            response.raise_for_status()
            return response.json()
        except requests.Timeout as exc:
            raise RuntimeError("Navidrome не отвечает") from exc
        except requests.HTTPError as exc:
            raise RuntimeError(f"Navidrome ответил ошибкой HTTP {exc.response.status_code}") from exc
        except requests.ConnectionError as exc:
            raise RuntimeError("Нет соединения с Navidrome") from exc
        except (requests.RequestException, ValueError) as exc:
            raise RuntimeError("Navidrome не отдал список песен") from exc

    token = ask("POST", "/auth/login", json={"username": username, "password": password}).get("token")
    if not token:
        raise RuntimeError("Navidrome не отдал список песен")

    def songs(order):
        return ask("GET", "/api/song", headers={"X-ND-Authorization": f"Bearer {token}"},
                   params={"_sort": order, "_order": "DESC", "_start": 0, "_end": count})

    with ThreadPoolExecutor(2) as pool:
        found = {song["id"]: song for page in pool.map(songs, ("playCount", "playDate")) for song in page}
    return [song for song in found.values() if song.get("playCount")]


def navidrome_scan_monitor():
    while True:
        state.navidrome_scan_event.wait()
        state.navidrome_scan_event.clear()
        try:
            while navidrome_call("getScanStatus").get("scanStatus", {}).get("scanning"):
                time.sleep(0.5)
            navidrome_call("startScan", **({"target": NAVIDROME_SCAN_TARGETS} if NAVIDROME_SCAN_TARGETS else {}))
            while navidrome_call("getScanStatus").get("scanStatus", {}).get("scanning"):
                time.sleep(0.5)
        except Exception as exc:
            log.warning("Could not refresh Navidrome after playlist update: %s", exc)
