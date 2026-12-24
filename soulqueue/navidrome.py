"""Подключение к Navidrome и обновление его библиотеки."""
import hashlib
import logging
import time
import uuid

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
