"""Продолжение «Волны по запросу» по просьбе плеера."""
import datetime
import json
import time

import pytest

from soulqueue import autofill, navidrome, playlists, portions, state, wave, wave_sources as sources
from soulqueue.db import connect, get_track, settings
from test_wave import clean, finished, pause, song  # noqa: F401

HOUR = 3600
TRACK = {"kind": "track", "artist": "Кино", "title": "Группа крови"}


@pytest.fixture(autouse=True)
def reset(client):
    autofill.current.update(error=None, caught_up=False)
    autofill.MINE.reset()
    autofill.REQUEST.reset()


@pytest.fixture
def world(monkeypatch):
    """Похожие названы по отправной точке; прослушивания Navidrome — {путь: время}."""
    plays = {}

    def similar(source, artist, title, pick):
        return [song(f"{artist}>{n}", "Песня", n) for n in range(40)]
    monkeypatch.setattr(sources, "similar", similar)
    monkeypatch.setattr(sources, "own_songs", lambda source, artist, count=50: [song(artist, f"Своя {n}", -n) for n in range(20)])
    monkeypatch.setattr(navidrome, "configured", lambda: True)
    monkeypatch.setattr(navidrome, "played_songs", lambda count: [])
    monkeypatch.setattr(navidrome, "songs_by_path", lambda paths: {path: path for path in paths})
    monkeypatch.setattr(navidrome, "last_played", lambda count: [
        {"path": path, "playDate": datetime.datetime.fromtimestamp(at, datetime.timezone.utc).isoformat()} for path, at in plays.items()])
    monkeypatch.setattr(portions, "LOOKUP_SECONDS", 0)
    portions.lookup.update(next=0.0, error=None)
    return plays


def order(client, about=TRACK, limit=12):
    job = client.post("/api/wave/start", json={"about": about, "limit": limit, "source": "yandex"}).json["job"]
    finished(client, job)
    settle()
    return job


def settle():
    for _ in range(300):
        if not wave.any_run():
            return
        pause()
    raise AssertionError("Подбор не закончился")


def download_all(base):
    """Скачать всё, что стоит в очереди. Вернуть названия по порядку."""
    with connect() as db:
        rows = db.execute("SELECT id,title FROM tracks WHERE status='queued' ORDER BY rowid").fetchall()
    folder = base / "playlists" / "Волна по запросу"
    folder.mkdir(exist_ok=True)
    for row in rows:
        path = f"Волна по запросу/{row['id']}.mp3"
        (base / "playlists" / path).write_bytes(b"x")
        with connect() as db:
            db.execute("UPDATE tracks SET status='downloaded',local_path=? WHERE id=?", (path, row["id"]))
        playlists.append_navidrome_playlist_entry(get_track(row["id"]), path)
    return [row["title"] for row in rows]


def listen(world, count, at=None):
    entries = [entry for entry in playlists._playlist_entries("wave_request") if entry["path"] not in world][:count]
    now = at or time.time()
    for shift, entry in enumerate(entries):
        world[entry["path"]] = now + shift / 100
    return [entry["title"] for entry in entries]


def test_refill_does_not_overwrite_a_wave_picked_by_hand(client, world, base):
    run = order(client, limit=4)
    playlists.start_request("другая", time.time(), {"kind": "artist", "artist": "Алиса", "title": ""})
    before = len(client.get("/api/tracks").json)
    wave.start(15, "known", "yandex", job_id=run, about=TRACK, recent=[])
    settle()
    assert len(client.get("/api/tracks").json) == before and settings()["wave_request_run"] == "другая"


@pytest.mark.parametrize("source", ["yandex", "all"])
def test_artist_refill_keeps_own_songs_in_its_half(client, world, source):
    sent = []
    wave.recommend(16, "known", source, about={"kind": "artist", "artist": "Кино"}, recent=[("Алиса", "Мы вместе"), ("ДДТ", "Осень")],
                   job=wave.start_job("j"), send=lambda items: sent.extend(items) or True)
    names = [item["artist"] for item in sent]
    assert len(names) == 16 and sum(name.startswith("Кино") for name in names) == 8 and names.count("Кино") == 2
    assert {name.split(">")[0] for name in names[8:]} <= {"Алиса", "ДДТ", "Кино"}


@pytest.fixture
def more(client):
    headers = {"X-API-Key": client.post("/api/access-key").json["key"]}
    return lambda run, **body: client.post(f"/api/v1/wave/{run}/more", headers=headers, json=body)


def test_nothing_is_ordered_until_the_player_asks(client, world, base, more):
    run = order(client, limit=4)
    first = download_all(base)
    listen(world, 4)
    client.put("/api/wave/config", json={"autofill": False})
    for enabled in (False, True):
        client.put("/api/wave/config", json={"autofill": enabled})
        autofill.check()
        assert wave.any_run() is None and download_all(base) == []
    assert more(run).json == {"id": run, "started": True}
    settle()
    added = download_all(base)
    assert len(first) == 4 and len(added) == 15 and settings()["wave_request_run"] == run
    payload = portions.payload(run)
    assert payload["done"] and [item["position"] for item in payload["items"]] == list(range(1, 20))


def test_half_from_the_track_and_half_from_what_was_just_heard(client, world, base, more):
    run = order(client)
    first = download_all(base)
    singers = {title.split(" - ")[0] for title in listen(world, 5)}  # Сервис об этом ещё не знает.
    more(run)
    settle()
    added = download_all(base)
    assert len(added) == 15 and not set(added) & set(first)
    parents = [title.split(" - ")[0].rsplit(">", 1)[0] for title in added]
    assert parents.count("Кино") == 8 and all(parent in singers for parent in parents if parent != "Кино")


def test_continuation_goes_from_the_track_until_something_is_heard(client, world, base, more, monkeypatch):
    run = order(client, limit=4)
    download_all(base)

    def broken(count):
        raise RuntimeError("Navidrome не отвечает")
    monkeypatch.setattr(navidrome, "last_played", broken)
    assert more(run).json["started"]
    settle()
    added = download_all(base)
    assert len(added) == 15 and all(title.startswith("Кино>") for title in added)


def test_heard_leaves_the_wave_and_its_portion_after_a_break(client, world, base):
    run = order(client)
    download_all(base)
    listen(world, 3, time.time() + 1)
    autofill.check()
    assert len(portions.payload(run)["items"]) == 12
    with connect() as db:
        # Очередь могли очистить: порция узнаёт ушедшие треки по файлам.
        db.execute("DELETE FROM tracks")
        db.execute("UPDATE settings SET value=? WHERE key='wave_request_last_heard'", (time.time() - 3 * HOUR,))
    for path in world:
        world[path] -= 3 * HOUR
    autofill.check()
    assert [item["position"] for item in portions.payload(run)["items"]] == list(range(4, 13))
    assert len(playlists._playlist_entries("wave_request")) == 9 and wave.any_run() is None


def test_new_request_replaces_a_running_continuation(client, world, base):
    old = order(client, limit=4)
    download_all(base)
    wave.running["wave_request"] = {"key": old, "about": TRACK, "refill": True}
    # Тот же трек, но заказал его пользователь: волна начинается заново.
    reply = client.post("/api/wave/start", json={"about": TRACK, "limit": 4, "source": "yandex"}).json
    assert reply["started"] and reply["job"] != old
    finished(client, reply["job"])
    assert playlists._playlist_entries("wave_request") == []


def test_wave_picked_by_hand_can_be_continued(client, world, base, more):
    result = client.post("/api/wave/recommendations", json={"about": TRACK, "limit": 4, "source": "yandex", "job": "j1"}).json
    client.post("/api/playlists", json={**result["playlist"], "items": result["items"], "queue": True})
    download_all(base)
    assert more("j1").json["started"]
    settle()
    assert json.loads(settings()["wave_request_about"]) == TRACK and len(download_all(base)) == 15


def test_requests_for_more_that_change_nothing(client, world, base, more):
    run = order(client, limit=15)
    assert more(run).json == {"id": run, "started": False}  # Первые треки ещё в работе.
    download_all(base)
    # Волна начата прежней версией: о чём она, говорит плеер.
    playlists.remember_request(None)
    assert more(run).status_code == 400
    assert more(run, about=TRACK).json["started"] and playlists.request_wave() == (run, TRACK)
    settle()
    other = order(client, {"kind": "artist", "artist": "Алиса"})
    assert more(run).status_code == 409 and settings()["wave_request_run"] == other
