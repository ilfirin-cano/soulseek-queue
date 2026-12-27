import threading
import time

import pytest

from soulqueue import catalog, navidrome, portions, singles, state, wave, wave_sources as sources
from soulqueue.db import connect, get_track, update_track
from soulqueue.files import move_completed_file
from soulqueue.playlists import _playlist_m3u_content


@pytest.fixture
def key(client):
    return {"X-API-Key": client.post("/api/access-key").json["key"]}


@pytest.fixture
def catalogs(monkeypatch):
    """Ответы каталогов: имя -> список находок или исключение."""
    table = {}

    def ask(name, query, kind):
        value = table.get(name, [])
        if isinstance(value, Exception):
            raise value
        return [{"cover": None, "url": "", **item} for item in value]
    monkeypatch.setattr(catalog, "_ask", ask)
    return table


def test_search_corrects_typos_and_prefers_agreement(client, key, catalogs):
    catalogs["deezer"] = [{"artist": "CAGMO", "title": "Лесник"}, {"artist": "Король и Шут", "title": "Лесник (Remastered)"}]
    catalogs["youtube"] = [{"artist": "Король и Шут", "title": "Лесник", "cover": "http://c"}, {"artist": "Король и Шут", "title": "Лесник (кавер)"}]
    catalogs["yandex"] = sources.SourceError("Яндекс недоступен")
    data = client.get("/api/v1/search?q=Кароль и Шут лестник", headers=key).json
    first = data["items"][0]
    assert (first["artist"], first["title"], first["cover"], first["sources"]) == ("Король и Шут", "Лесник", "http://c", ["Deezer", "YouTube Music"])
    assert len(data["items"]) == 2 and data["errors"] == ["Яндекс недоступен"] and "score" not in first
    # Версия нужна, только если о ней спросили.
    assert "Лесник (кавер)" in [item["title"] for item in client.get("/api/v1/search?q=лесник кавер", headers=key).json["items"]]


def test_search_artists_and_refusals(client, key, catalogs):
    catalogs["deezer"] = [{"artist": "Metallica"}, {"artist": "Metalica"}]
    catalogs["youtube"] = [{"artist": "Metallica"}]
    items = client.get("/api/v1/search?q=Metalica&kind=artist", headers=key).json["items"]
    assert [item["artist"] for item in items] == ["Metallica", "Metalica"]
    assert client.get("/api/v1/search?q=", headers=key).status_code == 400
    assert client.get("/api/v1/search?q=a&kind=album", headers=key).status_code == 400
    assert client.get("/api/v1/search?q=a").status_code == 401
    for name in catalog.CATALOGS:
        catalogs[name] = sources.SourceError(name)
    assert client.get("/api/v1/search?q=a", headers=key).status_code == 502


def test_slow_catalog_does_not_hold_the_rest(client, monkeypatch):
    monkeypatch.setattr(catalog, "LATE_SECONDS", .05)
    monkeypatch.setattr(catalog, "_ask", lambda name, query, kind: threading.Event().wait(1) or [] if name == "youtube" else
                        [{"artist": "Ария", "title": "Штиль", "cover": None, "url": ""}])
    started = time.monotonic()
    items, errors = catalog.find("штиль")
    assert time.monotonic() - started < .8 and items and errors == ["YouTube Music отвечает слишком долго"]


def order(client, key, artist="Ария", title="Штиль"):
    return client.post("/api/v1/downloads", headers=key, json={"artist": artist, "title": title})


def track_of(title):
    with connect() as db:
        return db.execute("SELECT * FROM tracks WHERE title=?", (title,)).fetchone()


def finish(base, track_id, name):
    """Файл скачан slskd и переносится в библиотеку."""
    (base / "downloads" / name).write_bytes(name.encode())
    update_track(track_id, status="downloaded", username="u", filename=name, filesize=0)
    return move_completed_file(get_track(track_id))


def test_single_track_goes_to_downloads_playlist(client, key, base, monkeypatch):
    old = base / "playlists/Загрузки/Старый.mp3"
    old.parent.mkdir()
    old.write_bytes(b"x")
    state.set_paused(True)
    answer = order(client, key)
    assert answer.status_code == 202 and answer.json["started"] and answer.json["item"]["state"] == "waiting"
    assert not state.pause_event.is_set()
    assert order(client, key, "АРИЯ", "Штиль").json["started"] is False  # Уже в работе.
    order(client, key, title="Осколок льда")
    assert finish(base, track_of("Ария - Штиль")["id"], "shtil.mp3") == "Загрузки/shtil.mp3"
    finish(base, track_of("Ария - Осколок льда")["id"], "oskolok.mp3")
    lines = [line for line in _playlist_m3u_content("downloads").splitlines() if not line.startswith("#")]
    assert lines == ["Загрузки/oskolok.mp3", "Загрузки/shtil.mp3", "Загрузки/Старый.mp3"]
    assert (base / "playlists/Загрузки.m3u").is_file()
    monkeypatch.setattr(navidrome, "configured", lambda: True)
    monkeypatch.setattr(navidrome, "songs_by_path", lambda paths: {path: f"id-{path}" for path in paths})
    portions.lookup["next"] = 0
    items = client.get("/api/v1/downloads", headers=key).json["items"]
    assert [(item["title"], item["state"], item["navidrome_id"]) for item in items] == [
        ("Осколок льда", "ready", "id-Загрузки/oskolok.mp3"), ("Штиль", "ready", "id-Загрузки/shtil.mp3")]
    assert items[1]["key"] == catalog.item_key("Ария", "Штиль")
    assert order(client, key).json["started"] is False  # Уже скачан.


def test_failed_download_is_tried_again_in_place(client, key):
    order(client, key)
    track = track_of("Ария - Штиль")
    update_track(track["id"], status="not_found", result="Ничего не найдено")
    assert client.get("/api/v1/downloads", headers=key).json["items"][0]["state"] == "not_found"
    assert order(client, key).json["started"]
    assert get_track(track["id"])["status"] == "queued" and len(singles.listing()["items"]) == 1
    client.delete(f"/api/tracks/{track['id']}")
    assert singles.listing()["items"][0]["state"] == "removed"
    assert order(client, key).json["item"]["state"] == "waiting" and len(singles.listing()["items"]) == 1


def test_download_needs_both_names_and_survives_old_portions(client, key):
    assert order(client, key, title="").status_code == 400
    assert client.get("/api/v1/downloads", headers=key).json["items"] == []
    order(client, key)
    for number in range(portions.KEEP + 2):
        portions.begin(f"p{number}")
    assert len(singles.listing()["items"]) == 1


def test_single_track_is_searched_before_waves(client, key, add_track):
    from soulqueue import searches
    add_track("wave", playlist_id="wave_request", title="Волна - Песня", created=time.time())
    order(client, key)
    assert get_track(searches.claim_tracks()[0])["title"] == "Ария - Штиль"


def test_log_shows_search_and_download_of_single_track(client, key, base, slskd):
    from soulqueue import searches
    slskd.responses = [{"username": "peer", "hasFreeUploadSlot": True, "uploadSpeed": 9_000_000, "queueLength": 0,
                        "files": [{"filename": "Музыка\\Ария - Штиль.mp3", "size": 5, "bitRate": 320, "length": 300}]}]
    order(client, key)
    for track_id in searches.claim_tracks():
        searches.process_track(track_id)
    track = track_of("Ария - Штиль")
    assert track["status"] == "download_queued"
    (base / "downloads" / "Ария - Штиль.mp3").write_bytes(b"12345")
    update_track(track["id"], status="downloaded", result="Completed, Succeeded")
    move_completed_file(get_track(track["id"]))
    rows = client.get("/api/wave/log").json["entries"]
    assert rows[0]["status"] == "api" and "POST /api/v1/downloads" in rows[0]["text"]
    assert {row["track"] for row in rows[1:]} == {"Ария - Штиль"}
    statuses = list(dict.fromkeys(row["status"] for row in rows[1:]))
    assert statuses == ["queued", "claimed", "searching", "found", "download_queuing", "download_queued", "downloaded"]
    assert any("файл у peer" in row["text"] for row in rows) and rows[-1]["text"].endswith("перемещено в Загрузки/Ария - Штиль.mp3")


def test_full_log_keeps_the_newest_lines(client, monkeypatch):
    monkeypatch.setattr(wave, "FULL_LOG", 3)
    for number in range(5):
        wave.log_event("api", str(number))
    assert [row["text"] for row in client.get("/api/wave/log").json["entries"]] == ["2", "3", "4"]
