"""Автопополнение «Волны по запросу»."""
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


def test_half_from_the_track_and_half_from_what_was_heard(client, world, base):
    run = order(client)
    first = download_all(base)
    autofill.check()
    settle()
    assert len(first) == 12 and settings()["wave_request_tries"] == "0"  # Запаса хватает.
    heard = listen(world, 5)
    autofill.check()
    settle()
    added = download_all(base)
    assert len(added) == 15 and not set(added) & set(first)
    parents = [title.split(" - ")[0].rsplit(">", 1)[0] for title in added]
    singers = {title.split(" - ")[0] for title in heard}
    assert parents.count("Кино") == 8 and all(parent in singers for parent in parents if parent != "Кино")
    # Прежние треки остались в плейлисте, порция та же.
    assert len(playlists._playlist_entries("wave_request")) == 27 and settings()["wave_request_run"] == run
    payload = portions.payload(run)
    assert payload["done"] and [item["position"] for item in payload["items"]] == list(range(1, 28))


def test_refill_goes_from_the_track_alone_until_something_is_heard(client, world, base):
    order(client, limit=4)
    first = download_all(base)
    autofill.check()
    settle()
    added = download_all(base)
    assert len(first) == 4 and len(added) == 15 and all(title.startswith("Кино>") for title in added)


def test_heard_leaves_the_wave_and_its_portion_after_a_break(client, world, base):
    run = order(client)
    download_all(base)
    listen(world, 3)
    autofill.check()
    settle()
    assert len(portions.payload(run)["items"]) == 27
    with connect() as db:
        # Очередь могли очистить: порция узнаёт ушедшие треки по файлам.
        db.execute("DELETE FROM tracks WHERE status='downloaded'")
        db.execute("UPDATE settings SET value=? WHERE key='wave_request_last_heard'", (time.time() - 3 * HOUR,))
    for path in world:
        world[path] -= 3 * HOUR
    autofill.check()
    items = portions.payload(run)["items"]
    assert [item["position"] for item in items] == list(range(4, 28))
    assert len(playlists._playlist_entries("wave_request")) == 9


def test_new_request_stops_refill_and_starts_over(client, world, base, monkeypatch):
    order(client, limit=4)
    download_all(base)
    started = []
    start = wave.start

    def hold(*args, **kwargs):
        started.append(kwargs)
        wave.running["wave_request"] = {"key": kwargs["job_id"], "about": kwargs["about"], "refill": True}
        return kwargs["job_id"], True
    monkeypatch.setattr(wave, "start", hold)
    autofill.check()
    monkeypatch.setattr(wave, "start", start)
    old = started[0]["job_id"]
    # Тот же трек, но заказал его пользователь: волна начинается заново.
    reply = client.post("/api/wave/start", json={"about": TRACK, "limit": 4, "source": "yandex"}).json
    assert reply["started"] and reply["job"] != old
    finished(client, reply["job"])
    assert settings()["wave_request_tries"] == "0" and playlists._playlist_entries("wave_request") == []


def test_refill_does_not_overwrite_a_wave_picked_by_hand(client, world, base):
    run = order(client, limit=4)
    playlists.start_request("другая", time.time(), {"kind": "artist", "artist": "Алиса", "title": ""})
    before = len(client.get("/api/tracks").json)
    wave.start(15, "known", "yandex", job_id=run, about=TRACK, recent=[])
    settle()
    assert len(client.get("/api/tracks").json) == before and settings()["wave_request_run"] == "другая"


def test_wave_picked_by_hand_is_refilled_too(client, world, base):
    result = client.post("/api/wave/recommendations", json={"about": TRACK, "limit": 4, "source": "yandex", "job": "j1"}).json
    client.post("/api/playlists", json={**result["playlist"], "items": result["items"], "queue": True})
    download_all(base)
    autofill.check()
    settle()
    assert json.loads(settings()["wave_request_about"]) == TRACK and len(download_all(base)) == 15
    assert client.get("/api/wave/config").json["autofill"]["request"] == {"about": "«Кино — Группа крови»", "ready": 19, "pending": 0}


def test_player_knows_whether_the_portion_will_grow(client, world, base):
    headers = {"X-API-Key": client.post("/api/access-key").json["key"]}
    run = order(client)

    def growing(portion=run):
        return client.get(f"/api/v1/wave/{portion}", headers=headers).json["growing"]
    assert growing()
    state.set_paused(True)
    assert not growing()
    state.set_paused(False)
    client.put("/api/wave/config", json={"autofill": False})
    assert not growing()
    client.put("/api/wave/config", json={"autofill": True})
    other = order(client, {"kind": "artist", "artist": "Алиса"})
    assert growing(other) and not growing()


@pytest.mark.parametrize("source", ["yandex", "all"])
def test_artist_refill_keeps_own_songs_in_its_half(client, world, source):
    sent = []
    wave.recommend(16, "known", source, about={"kind": "artist", "artist": "Кино"}, recent=[("Алиса", "Мы вместе"), ("ДДТ", "Осень")],
                   job=wave.start_job("j"), send=lambda items: sent.extend(items) or True)
    names = [item["artist"] for item in sent]
    assert len(names) == 16 and sum(name.startswith("Кино") for name in names) == 8 and names.count("Кино") == 2
    assert {name.split(">")[0] for name in names[8:]} <= {"Алиса", "ДДТ", "Кино"}


def test_player_near_the_end_gets_more_despite_the_stock(client, world, base):
    headers = {"X-API-Key": client.post("/api/access-key").json["key"]}
    run = order(client, limit=15)

    def more(portion=run, **body):
        return client.post(f"/api/v1/wave/{portion}/more", headers=headers, json=body)
    assert more().json == {"id": run, "started": False}  # Первые треки ещё в работе.
    assert len(download_all(base)) == 15
    client.put("/api/wave/config", json={"autofill": False})
    assert more().json == {"id": run, "started": True}
    settle()
    assert len(download_all(base)) == 15 and len(portions.payload(run)["items"]) == 30
    # Волна начата прежней версией: о чём она, говорит плеер.
    playlists.remember_request(None)
    assert more().status_code == 400
    assert more(about=TRACK).json["started"] and playlists.request_wave() == (run, TRACK)
    settle()
    other = order(client, {"kind": "artist", "artist": "Алиса"})
    assert more().status_code == 409 and settings()["wave_request_run"] == other
