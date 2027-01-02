"""Другие пользователи: у каждого свой ключ плеера, свой вход в Navidrome и свои волны и «Загрузки».

Владелец сервиса сюда не входит: его номер пустой, а ключ и подключение к Navidrome лежат в настройках.
Подбор у всех одинаковый и с общими настройками, но отталкивается от прослушиваний того, чья это волна.
"""
import hashlib
import logging
import secrets
import sqlite3
import time

from . import autofill, navidrome, playlists, wave, waves
from .config import PERSONAL_PLAYLISTS, PERSONAL_SETTINGS, is_request, personal_id
from .db import as_person, connect

log = logging.getLogger("soulqueue")
# Почему плейлисты не удалось передать их хозяевам после последнего сканирования.
handover = {"error": None}


def digest(key):
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def new_key():
    return secrets.token_urlsafe(32)


def everyone():
    """Номера всех, для кого работает сервис; первым — владелец."""
    with connect() as db:
        return ["", *(row["id"] for row in db.execute("SELECT id FROM people ORDER BY created"))]


def by_digest(key_hash):
    """Чей это ключ или None."""
    with connect() as db:
        row = db.execute("SELECT id FROM people WHERE key_hash=?", (key_hash,)).fetchone()
    return row["id"] if row else None


def listing():
    with connect() as db:
        rows = db.execute("SELECT id,username FROM people ORDER BY created").fetchall()
    result = []
    for row in rows:
        with as_person(row["id"]):
            result.append({"id": row["id"], "username": row["username"], "problem": autofill.own().error})
    return result


def add(username, password):
    """Добавить человека или, если он уже есть, сменить сохранённый пароль. Вернуть (номер, новый ключ или None)."""
    username, password = str(username or "").strip(), str(password or "")
    if not username or not password:
        raise ValueError("Укажите имя пользователя и пароль Navidrome.")
    if not navidrome.configured():
        raise ValueError("Сначала подключите Navidrome: через него плейлисты попадают к другим пользователям.")
    url, owner, owner_password = navidrome.connection()
    if username.casefold() == owner.casefold():
        raise ValueError("Это пользователь самого сервиса, он уже подключён.")
    try:
        found = navidrome.log_in((url, username, password))
    except RuntimeError as exc:
        raise ValueError(f"{exc}. Пользователь не добавлен.") from exc
    try:
        admin = navidrome.log_in((url, owner, owner_password)).get("isAdmin")
    except RuntimeError as exc:
        raise ValueError(f"Вход сервиса в Navidrome не работает: {exc}.") from exc
    if not admin:
        raise ValueError("Сервис подключён к Navidrome без прав администратора, поэтому не сможет передавать плейлисты другим. "
                         "Подключите его под администратором.")
    username = found.get("username") or username   # Navidrome не различает регистр имени.
    with connect() as db:
        known = db.execute("SELECT id FROM people WHERE username=? OR navidrome_id=?", (username, found.get("id"))).fetchone()
        if known:
            db.execute("UPDATE people SET username=?,password=?,navidrome_id=? WHERE id=?", (username, password, found.get("id"), known["id"]))
    if known:
        wave.forget_navidrome()
        return known["id"], None
    person_id, key = secrets.token_hex(4), new_key()
    with connect() as db:
        try:
            db.execute("INSERT INTO people(id,username,password,key_hash,navidrome_id,created) VALUES(?,?,?,?,?,?)",
                       (person_id, username, password, digest(key), found.get("id"), time.time()))
        except sqlite3.IntegrityError as exc:
            raise ValueError("Этот пользователь уже добавлен.") from exc
    return person_id, key


def replace_key(person_id):
    """Новый ключ вместо прежнего или None, если такого человека нет."""
    key = new_key()
    with connect() as db:
        changed = db.execute("UPDATE people SET key_hash=? WHERE id=?", (digest(key), person_id)).rowcount
    return key if changed else None


def remove(person_id):
    """Убрать человека, его плейлисты и очередь. Скачанные файлы остаются. Вернуть удалённые записи очереди или None."""
    if person_id not in everyone()[1:]:
        return None
    ids = [personal_id(base, person_id) for base in PERSONAL_PLAYLISTS]
    marks = ",".join("?" for _ in ids)
    with connect() as db:
        # Сначала сам человек: с этой минуты его ключ не действует, а идущий подбор ничего не добавит.
        db.execute("DELETE FROM people WHERE id=?", (person_id,))
    wave.abandon(ids)
    with connect() as db:
        tracks = db.execute(f"SELECT * FROM tracks WHERE playlist_id IN ({marks})", ids).fetchall()
        db.execute(f"DELETE FROM tracks WHERE playlist_id IN ({marks})", ids)
        db.execute("DELETE FROM wave_shown WHERE person=?", (person_id,))
        db.executemany("DELETE FROM settings WHERE key=?", [(personal_id(key, person_id),) for key in PERSONAL_SETTINGS])
        db.execute("DELETE FROM wave_portion_items WHERE portion_id=?", (ids[-1],))
        db.execute("DELETE FROM wave_portions WHERE id=?", (ids[-1],))
        db.execute(f"DELETE FROM waves WHERE playlist_id IN ({marks})", ids)
        # Записи убранных волн остались, хотя самих плейлистов уже нет.
        db.execute(f"DELETE FROM playlist_entries WHERE playlist_id IN ({marks})", ids)
    for playlist_id in ids:
        playlists.delete_playlist(playlist_id)
    autofill.forget(person_id)
    return tracks


def hand_over():
    """Отдать личные плейлисты их хозяевам и назвать волны по их содержанию.

    Navidrome записывает все M3U на первого администратора, но сменённого владельца и название потом сохраняет.
    Место волны занимает то одна, то другая, а плейлист в Navidrome остаётся тем же, поэтому меняется его название.
    """
    with connect() as db:
        people = db.execute("SELECT id,navidrome_id FROM people").fetchall()
        names = dict(db.execute("SELECT id,name FROM recommendation_playlists").fetchall())
    mine = {}   # {файл: (чей, название, меняется ли название со временем)}
    for person_id, navidrome_id in [("", None), *((row["id"], row["navidrome_id"]) for row in people)]:
        for base, title in PERSONAL_PLAYLISTS.items():
            playlist_id = personal_id(base, person_id)
            one = waves.get(playlist_id) if is_request(playlist_id) else None
            if playlist_id in names and (person_id or one):
                mine[f"{playlists.safe_playlist_folder(names[playlist_id])}.m3u"] = navidrome_id, one and waves.title(one) or title, bool(one)
    if not mine:
        handover["error"] = None
        return
    try:
        for playlist in navidrome.native_call("GET", "playlist"):
            path = playlist.get("path")
            owner, title, changing = next((to for file, to in mine.items() if path and navidrome.same_path(path, file)), (None, None, False))
            # Запись передаётся целиком: старые версии Navidrome стирают поля, которых нет в запросе.
            if owner and playlist.get("ownerId") != owner:
                navidrome.native_call("PUT", f"playlist/{playlist['id']}", json={**playlist, "ownerId": owner, "name": title, "public": False})
            elif changing and playlist.get("name") != title:
                rename(playlist, title)
        handover["error"] = None
    except RuntimeError as exc:
        handover["error"] = f"Плейлисты не удалось передать их владельцам: {exc}"
        log.warning("Could not hand playlists over: %s", exc)


def rename(playlist, title):
    """Без прав администратора Navidrome не даёт менять чужое; плейлист тогда остаётся «Волной по запросу», и это не сбой."""
    try:
        navidrome.native_call("PUT", f"playlist/{playlist['id']}", json={**playlist, "name": title})
    except RuntimeError as exc:
        log.info("Could not rename playlist: %s", exc)


def delete_imported(file):
    """Убрать из Navidrome плейлист удалённого M3U: сам он его не удаляет."""
    if not navidrome.configured():
        return
    try:
        for playlist in navidrome.native_call("GET", "playlist"):
            if playlist.get("path") and navidrome.same_path(playlist["path"], file):
                navidrome.native_call("DELETE", f"playlist/{playlist['id']}")
    except RuntimeError as exc:
        log.warning("Could not delete playlist from Navidrome: %s", exc)
