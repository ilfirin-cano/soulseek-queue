"""Обновления плеера: последний APK берётся из релизов GitHub, хранится рядом с базой и отдаётся телефону."""
import hashlib
import logging
import pathlib
import re
import threading
import time

import requests

from . import wave
from .config import APP_REPOSITORY, DB_PATH

log = logging.getLogger("soulqueue")
FOLDER = pathlib.Path(DB_PATH).parent / "app"
# Так файл называет сборка плеера: версия, номер сборки, архитектура. Другие архитектуры не нужны.
NAME = re.compile(r"wavio-f-(\d+(?:\.\d+)+)-(\d+)-arm64-v8a\.apk")
CHECK_SECONDS = 3600
FRESH_SECONDS = 60     # чаще GitHub не спрашивается, сколько бы раз ни нажали кнопку
TIMEOUT = (5, 8)       # плеер ждёт ответа 15 секунд
check_lock = threading.Lock()
checked_at, problem, download = 0.0, None, None
percent = 0            # сколько скачано, пока идёт загрузка


def described(name):
    version, build = NAME.fullmatch(name).groups()
    return {"build": int(build), "version": version, "name": name}


def latest():
    """Скачанная сборка с наибольшим номером или None. Незаконченные загрузки лежат под другим именем."""
    found = [{**described(path.name), "size": path.stat().st_size,
              "page": f"https://github.com/{APP_REPOSITORY}/releases/tag/{path.stem}"}
             for path in FOLDER.glob("*.apk") if NAME.fullmatch(path.name)]
    return max(found, key=lambda item: item["build"], default=None)


def apk(build):
    """Путь к скачанной сборке с этим номером или None."""
    item = latest()
    return FOLDER / item["name"] if item and item["build"] == build else None


def newest_release():
    """Файл самой новой сборки в релизах. /releases/latest не подходит: предварительные выпуски он пропускает."""
    reply = requests.get(f"https://api.github.com/repos/{APP_REPOSITORY}/releases", params={"per_page": 30},
                         headers={"Accept": "application/vnd.github+json"}, timeout=TIMEOUT)
    if reply.status_code in (403, 429):
        raise RuntimeError("GitHub временно ограничил число запросов с этого адреса")
    reply.raise_for_status()
    assets = [asset for release in reply.json() if not release["draft"] for asset in release["assets"]
              if asset["state"] == "uploaded" and NAME.fullmatch(asset["name"])]
    return max(assets, key=lambda asset: described(asset["name"])["build"], default=None)


def fetch(asset):
    """Скачать сборку и только после сверки размера и контрольной суммы показать её плееру."""
    global problem, percent
    target = FOLDER / asset["name"]
    part = target.with_suffix(".part")
    try:
        FOLDER.mkdir(parents=True, exist_ok=True)
        digest, size = hashlib.sha256(), 0
        with requests.get(asset["browser_download_url"], stream=True, timeout=(10, 60)) as reply, part.open("wb") as file:
            reply.raise_for_status()
            for chunk in reply.iter_content(1 << 18):
                file.write(chunk)
                digest.update(chunk)
                size += len(chunk)
                percent = min(99, size * 100 // max(1, asset["size"]))
        if size != asset["size"] or asset.get("digest") not in (None, f"sha256:{digest.hexdigest()}"):
            raise RuntimeError("файл скачался с ошибкой")
        part.replace(target)
        for path in FOLDER.iterdir():
            if path != target:
                path.unlink()
        wave.log_event("app", f"Скачана сборка {described(asset['name'])['build']}")
    except Exception as exc:
        part.unlink(missing_ok=True)
        problem = f"Не удалось скачать сборку: {exc}"
        log.warning("App build download failed: %s", exc)


def check(force=False):
    """Узнать о новой сборке и начать её скачивать, не дожидаясь конца. force — даже если только что спрашивали."""
    global checked_at, problem, download, percent
    with check_lock:
        if not APP_REPOSITORY or downloading() or (not force and time.time() - checked_at < FRESH_SECONDS):
            return
        try:
            asset, have = newest_release(), latest()
            problem, checked_at = None, time.time()
        except Exception as exc:
            problem = f"Не удалось узнать о новой сборке: {exc}"
            log.warning("App build check failed: %s", exc)
            return
        if asset and (not have or described(asset["name"])["build"] > have["build"]):
            percent = 0
            download = threading.Thread(target=fetch, args=(asset,), daemon=True, name="app-download")
            download.start()


def downloading():
    return bool(download and download.is_alive())


def state():
    # Сначала загрузка, потом файл: иначе закончившаяся между ними осталась бы незамеченной.
    busy = downloading()
    return {"latest": latest(), "downloading": busy, "percent": percent if busy else None,
            "problem": problem, "checked": checked_at or None}


def monitor():
    while True:
        check()
        time.sleep(CHECK_SECONDS)
