"""Поиск готовых файлов slskd и перенос их в библиотеку."""
import filecmp
import logging
import os
import pathlib
import re
import shutil
import threading

from . import library
from .config import DOWNLOAD_DESTINATION_PATH, SLSKD_DOWNLOADS_PATH, is_request, split_playlist
from .db import connect, get_track, update_track
from .playlists import append_navidrome_playlist_entry, downloads_folder, files_folder

log = logging.getLogger("soulqueue")
file_move_lock = threading.Lock()


def safe_path_segments(value):
    raw = str(value or "").replace("\\", "/")
    parts = [part for part in raw.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." or re.match(r"^[A-Za-z]:$", part) for part in parts):
        return None
    cleaned = [re.sub(r"[\x00-\x1f]", "", part).strip() for part in parts]
    return [part for part in cleaned if part] or None


def find_completed_file(track, transfer=None):
    if not SLSKD_DOWNLOADS_PATH or not os.path.isdir(SLSKD_DOWNLOADS_PATH):
        return None
    root = pathlib.Path(SLSKD_DOWNLOADS_PATH).resolve()
    expected_parts = safe_path_segments(track["filename"])
    if not expected_parts:
        return None
    size = int(track["filesize"] or 0)
    if transfer and transfer.get("localPath"):
        local = pathlib.Path(str(transfer["localPath"]))
        choices = [local] if local.is_absolute() else [root / local]
        for candidate in choices:
            try:
                resolved = candidate.resolve()
                if resolved.is_relative_to(root) and resolved.is_file() and (not size or resolved.stat().st_size == size):
                    return resolved
            except (OSError, ValueError):
                pass
    expected = (root / pathlib.Path(*expected_parts)).resolve()
    if expected.is_relative_to(root) and expected.is_file() and (not size or expected.stat().st_size == size):
        return expected
    # slskd may prepend a peer or destination directory; only accept one unambiguous file.
    target_name = expected_parts[-1].casefold()
    matches = []
    for folder, _, names in os.walk(root):
        for name in names:
            if name.casefold() != target_name:
                continue
            candidate = pathlib.Path(folder) / name
            try:
                if not size or candidate.stat().st_size == size:
                    matches.append(candidate.resolve())
                    if len(matches) > 1:
                        return None
            except OSError:
                continue
    return matches[0] if matches else None


def remove_empty_folders(folder):
    """Удалить папку, из которой забрали файл, и её родителей, пока они пусты. Сама папка загрузок остаётся."""
    root, folder = pathlib.Path(SLSKD_DOWNLOADS_PATH).resolve(), folder.resolve()
    while folder != root and folder.is_relative_to(root):
        try:
            folder.rmdir()  # Непустую папку rmdir не удаляет.
        except OSError:
            return
        folder = folder.parent


def move_completed_file(track, transfer=None):
    with file_move_lock:
        fresh = get_track(track["id"])
        moved = _move_completed_file_locked(fresh, transfer) if fresh else None
    if moved and fresh["playlist_id"]:
        library.release(fresh["playlist_id"])
    return moved


def _move_completed_file_locked(track, transfer=None):
    if not SLSKD_DOWNLOADS_PATH or not DOWNLOAD_DESTINATION_PATH:
        return None
    def defer_move(message):
        attempts = int(track["move_attempts"] or 0) + 1
        values = {"move_attempts": attempts}
        values["result"] = message
        update_track(track["id"], **values)

    if not os.path.isdir(SLSKD_DOWNLOADS_PATH):
        defer_move(f"Скачано · папка загрузок недоступна: {SLSKD_DOWNLOADS_PATH}")
        return None
    remote_parts = safe_path_segments(track["filename"])
    if not remote_parts:
        return None
    destination_root = pathlib.Path(DOWNLOAD_DESTINATION_PATH).resolve()
    folder_name = None
    if track["playlist_id"]:
        with connect() as db:
            playlist = db.execute("SELECT name FROM recommendation_playlists WHERE id=?", (track["playlist_id"],)).fetchone()
        if playlist or is_request(track["playlist_id"]):
            # Волну по запросу могли убрать, пока файл качался; в «Загрузки» он от этого не попадает.
            folder_name = files_folder(track["playlist_id"], playlist["name"] if playlist else "")
    folder_name = folder_name or downloads_folder(split_playlist(track["playlist_id"])[1])
    relative = pathlib.PurePosixPath(folder_name, remote_parts[-1])
    destination = (destination_root / pathlib.Path(*relative.parts)).resolve()
    if not destination.is_relative_to(destination_root):
        return None
    old_local_path = track["local_path"]
    source = None
    if old_local_path:
        existing = (destination_root / pathlib.PurePosixPath(old_local_path)).resolve()
        if existing.is_relative_to(destination_root) and existing.is_file():
            source = existing
    if not source:
        source = find_completed_file(track, transfer)
    if not source:
        defer_move("Скачано · ожидается файл в папке завершённых загрузок slskd")
        return None
    if source == destination and old_local_path == relative.as_posix():
        if track["recommendation_id"]:
            with connect() as db:
                db.execute("UPDATE recommendation_items SET local_path=? WHERE track_id=?", (relative.as_posix(), track["id"]))
        append_navidrome_playlist_entry(track, relative.as_posix())
        return None
    try:
        if source != destination:
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists():
                if filecmp.cmp(source, destination, shallow=False):
                    source.unlink()
                else:
                    stem, suffix = destination.stem, destination.suffix
                    index = 2
                    while destination.exists():
                        destination = destination.with_name(f"{stem} ({index}){suffix}")
                        index += 1
                    shutil.move(str(source), str(destination))
            else:
                shutil.move(str(source), str(destination))
            if not source.is_relative_to(destination_root):
                remove_empty_folders(source.parent)
        local_path = destination.relative_to(destination_root).as_posix()
        update_track(track["id"], local_path=local_path, move_attempts=0,
                     result=f"Скачано · перемещено в {local_path}")
        with connect() as db:
            db.execute("UPDATE recommendation_items SET local_path=? WHERE track_id=?", (local_path, track["id"]))
        append_navidrome_playlist_entry(track, local_path)
        return local_path
    except OSError as exc:
        log.warning("Could not move completed download %s: %s", track["id"], exc)
        defer_move(f"Скачано · ошибка переноса: {str(exc)[:220]}")
        return None
