"""Обновление библиотеки Navidrome."""
import hashlib
import logging
import time
import uuid

import requests

from . import state
from .config import NAVIDROME_PASSWORD, NAVIDROME_URL, NAVIDROME_USERNAME

log = logging.getLogger("soulqueue")


def configured():
    return bool(NAVIDROME_URL and NAVIDROME_USERNAME and NAVIDROME_PASSWORD)


def request_scan():
    if configured():
        state.navidrome_scan_event.set()


def navidrome_call(method, **params):
    salt = uuid.uuid4().hex
    token = hashlib.md5((NAVIDROME_PASSWORD + salt).encode("utf-8")).hexdigest()
    response = requests.get(
        f"{NAVIDROME_URL}/rest/{method}.view",
        params={"u": NAVIDROME_USERNAME, "t": token, "s": salt,
                "v": "1.16.1", "c": "soulseek-queue", "f": "json", **params},
        timeout=15,
    )
    response.raise_for_status()
    payload = response.json().get("subsonic-response", {})
    if payload.get("status") != "ok":
        error = payload.get("error", {})
        raise RuntimeError(f"Navidrome {method}: {error.get('message', payload.get('status', 'unknown error'))}")
    return payload


def navidrome_scan_monitor():
    while True:
        state.navidrome_scan_event.wait()
        state.navidrome_scan_event.clear()
        try:
            while navidrome_call("getScanStatus").get("scanStatus", {}).get("scanning"):
                time.sleep(2)
            navidrome_call("startScan")
            while navidrome_call("getScanStatus").get("scanStatus", {}).get("scanning"):
                time.sleep(2)
        except Exception as exc:
            log.warning("Could not refresh Navidrome after playlist update: %s", exc)
