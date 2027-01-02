"""Сохранённые волны: у каждой свой плейлист, а число плейлистов ограничено."""
import json
import time

import pytest

from soulqueue import autofill, db, people, playlists, portions, wave, waves
from soulqueue.db import as_person, connect, get_track, save_settings, settings
from test_people import server  # noqa: F401
from test_request_autofill import download_all, listen, more, order, reset, settle, world  # noqa: F401
from test_wave import clean  # noqa: F401


def artist(name):
    return {"kind": "artist", "artist": name, "title": ""}


@pytest.fixture
def api(client):
    headers = {"X-API-Key": client.post("/api/access-key").json["key"]}
    return lambda method, path, **body: client.open(f"/api/v1/{path}", method=method, headers=headers, json=body or None)


def places():
    return {one.about["artist"] or one.about["kind"]: one.playlist_id for one in waves.listing()}


def aged(**hours):
    """Слушали столько часов назад; начаты волны ещё раньше."""
    with connect() as conn:
        for name, ago in hours.items():
            conn.execute("UPDATE waves SET begun=0,heard=? WHERE about LIKE ?", (time.time() - ago * 3600, f"%{name}%"))


def test_each_wave_has_its_own_playlist_and_keeps_its_tracks(client, world, base, api):  # noqa: F811
    first = order(client, artist("Кино"), 4)
    tracks = download_all(base)
    second = order(client, artist("Алиса"), 4)
    download_all(base)
    assert places() == {"Кино": "wave_request", "Алиса": "wave_request2"}
    assert [entry["title"] for entry in playlists._playlist_entries("wave_request")] == tracks
    assert sorted(path.name for path in (base / "playlists").glob("*.m3u")) == ["Волна по запросу 2.m3u", "Волна по запросу.m3u"]
    assert [path.name for path in (base / "playlists").iterdir() if path.is_dir()] == ["Волна по запросу"]
    listen(world, 1)
    autofill.check()
    saved = api("GET", "wave/list").json
    assert saved["limit"] == 5 and [item["id"] for item in saved["waves"]] == [second, first]
    assert [(item["title"], item["tracks"], item["unheard"], item["replaceable"]) for item in saved["waves"]] == [
        ("Волна: Алиса", 4, 4, True), ("Волна: Кино", 4, 3, True)]
    assert saved["waves"][1]["heard"] and saved["waves"][1]["about"] == artist("Кино")
    assert portions.payload(first)["items"][0]["place"] == 1 and api("POST", f"wave/{first}/more").json["started"]
    settle()


def test_wave_not_heard_for_longest_gives_its_place(client, world, base):  # noqa: F811
    save_settings({"wave_slots": 2})
    order(client, artist("Кино"), 4)
    order(client, artist("Алиса"), 4)
    assert len(client.get("/api/tracks").json) == 8
    aged(Кино=1, Алиса=5)
    order(client, artist("Ария"), 4)
    assert places() == {"Кино": "wave_request", "Ария": "wave_request2"}
    assert {row["playlist_id"] for row in client.get("/api/tracks").json} == set(places().values()) and len(client.get("/api/tracks").json) == 8
    again = order(client, artist("  КИНО "), 4)   # Та же волна второго места не занимает.
    assert places() == {" КИНО".strip(): "wave_request", "Ария": "wave_request2"} and waves.latest().run == again


def test_lasting_waves_do_not_take_places(client):
    with wave.running_lock:
        assert [wave.place_for({"kind": kind}) for kind in ("starred", "precise")] == ["wave_starred", "wave_precise"]
    for n in range(7):
        about = artist(f"Группа {n}")
        playlists.start_request(wave.playlist_of(about)[0], f"r{n}", n, about)
    playlists.start_request("wave_starred", "s", 1, {"kind": "starred"})
    assert len(waves.listing()) == 6 and waves.by_run("s").lasting and not waves.by_run("r0") and waves.by_run("r6")


def test_waves_being_picked_take_places_too(client):
    wave.running["wave_request"] = {"key": "a", "about": artist("Кино"), "refill": False}
    assert wave.playlist_of(artist("Алиса")) == ("wave_request2", "Волна по запросу 2")
    assert wave.playlist_of(artist("Кино"))[0] == "wave_request"
    save_settings({"wave_slots": 1})
    assert wave.playlist_of(artist("Алиса"))[0] == "wave_request"


def test_smaller_limit_removes_the_least_heard(client, world, base):  # noqa: F811
    for name in ("Кино", "Алиса", "Ария"):
        order(client, artist(name), 4)
    download_all(base)
    aged(Кино=3, Алиса=2, Ария=1)
    save_settings({"wave_slots": 2})
    order(client, artist("ДДТ"), 4)
    assert set(places()) == {"ДДТ", "Ария"} and len(list((base / "playlists").glob("*.m3u"))) == 2


def test_song_from_another_wave_is_not_downloaded_again(client, world, base):  # noqa: F811
    order(client, artist("Кино"), 4)
    titles = download_all(base)
    path = playlists._playlist_entries("wave_request")[0]["path"]
    singer, title = titles[0].split(" - ")
    playlists.start_request("wave_request2", "вторая", time.time(), artist("Алиса"))
    stored = playlists.store_recommendation_playlist([{"artist": singer, "title": title}, {"artist": "Новый", "title": "Трек"}], "wave_request2", "Волна по запросу 2", "wave")
    playlists.take_saved("wave_request2", stored)
    assert playlists.queue_recommendations(stored)["added"] == 1
    portions.begin("вторая")
    portions.add("вторая", stored)
    assert [entry["path"] for entry in playlists._playlist_entries("wave_request2")] == [path]
    assert [item["state"] for item in portions.payload("вторая")["items"]] == ["ready", "waiting"]
    assert path in (base / "playlists" / "Волна по запросу 2.m3u").read_text(encoding="utf-8-sig")


def test_forgotten_wave_does_not_ban_its_tracks_for_others(client, world, base):  # noqa: F811
    order(client, artist("Кино"), 4)
    titles = download_all(base)
    with connect() as conn:
        conn.execute("DELETE FROM wave_shown")
        conn.execute("UPDATE tracks SET created=created-10*86400")
        conn.execute("UPDATE playlist_entries SET created=created-10*86400")
    key = wave.track_key(*titles[0].split(" - "))
    assert key in wave.remember([]).banned            # Эту волну сейчас слушают.
    aged(Кино=10 * 24)
    memory = wave.remember([], "wave_request2")
    assert key not in memory.banned | memory.early.keys() and memory.weights[key] < 1
    assert key in wave.remember([], "wave_request").banned   # А в самой этой волне повторов нет.


def test_removed_wave_frees_its_place(client, world, base, api, monkeypatch):  # noqa: F811
    deleted = []
    monkeypatch.setattr(people, "delete_imported", deleted.append)
    run = order(client, artist("Кино"), 4)
    titles = download_all(base)
    more_started = api("POST", f"wave/{run}/more").json["started"]
    settle()
    assert more_started and api("DELETE", f"wave/{run}").json == {"removed": True}
    assert api("DELETE", f"wave/{run}").json == {"removed": False} and api("POST", f"wave/{run}/more").status_code == 409
    assert api("GET", "wave/list").json["waves"] == [] and deleted == ["Волна по запросу.m3u"]
    assert not list((base / "playlists").glob("*.m3u")) and len(list((base / "playlists" / "Волна по запросу").iterdir())) == 4
    assert {row["status"] for row in client.get("/api/tracks").json} == {"downloaded"}   # Ненайденное ушло из очереди.
    assert titles[0].split(" - ")[1] in {title for _, title, kind, _ in wave._events([]) if kind == "unheard"}
    order(client, artist("Алиса"), 4)
    assert places() == {"Алиса": "wave_request"} and playlists._playlist_entries("wave_request") == []


def test_file_of_a_removed_wave_does_not_become_a_download(client, add_track, base):
    from soulqueue.files import move_completed_file
    add_track("t1", status="downloaded", playlist_id="wave_request3", username="u", filename="m\\Песня.mp3", filesize=1)
    (base / "downloads" / "Песня.mp3").write_bytes(b"x")
    assert move_completed_file(get_track("t1")) == "Волна по запросу/Песня.mp3"
    assert not list((base / "playlists").glob("*.m3u"))


def test_order_and_removal_accept_a_wave(client, world, base, api):  # noqa: F811
    run = order(client, artist("Кино"), 4)
    download_all(base)
    order(client, artist("Алиса"), 4)
    songs = [item["navidrome_id"] for item in portions.payload(run)["items"]]
    assert api("PUT", f"wave/{run}/order", navidrome_ids=songs[::-1]).json["changed"]
    assert [entry["path"] for entry in playlists._playlist_entries("wave_request")] == songs[::-1]
    assert api("PUT", "wave/x/order", navidrome_ids=[]).status_code == 404


def test_last_wave_of_the_previous_version_is_kept(client, base, add_track):
    def old(**values):
        with connect() as conn:
            conn.execute("DELETE FROM waves")
            conn.executemany("INSERT INTO settings(key,value) VALUES(?,?)", [(f"wave_request_{key}", str(value)) for key, value in values.items()])
            conn.execute("INSERT OR REPLACE INTO recommendation_playlists VALUES('wave_request','Волна по запросу','wave',1)")
            conn.execute("INSERT OR IGNORE INTO playlist_entries(playlist_id,position,path,title,created) VALUES('wave_request',1,'Волна по запросу/1.mp3','А - Б',6)")
        db.init_db()
        db.init_db()
    old(run="r", last_heard=7, about=json.dumps(artist("Кино")), **{"from": 5})
    assert waves.listing() == [("wave_request", artist("Кино"), "r", 5, 7)] and "wave_request_run" not in settings()
    old(run="s", last_heard=7, about='{"kind": "starred"}', **{"from": 5})
    assert waves.listing()[0].playlist_id == "wave_starred"
    with connect() as conn:
        assert [row[0] for row in conn.execute("SELECT playlist_id FROM playlist_entries")] == ["wave_starred"]
        assert [tuple(row) for row in conn.execute("SELECT id,name FROM recommendation_playlists")] == [("wave_starred", "Волна по запросу")]
    assert playlists.unique_playlist_name(*wave.playlist_of(artist("Кино"))[::-1]) == "Волна по запросу (2)"


def test_playlists_in_navidrome_are_named_by_content(client, server, base):  # noqa: F811
    with connect() as conn:
        conn.executemany("INSERT INTO recommendation_playlists VALUES(?,?,'wave',1)",
                         [("wave_request", "Волна по запросу"), ("wave_request2", "Волна по запросу 2"), ("my_wave", "Моя волна")])
    waves.begin("wave_request", "a", 1, {"kind": "track", "artist": "Кино", "title": "Группа крови"})
    waves.begin("wave_request2", "b", 1, None)
    server.playlists = [{"id": str(n), "name": name, "path": f"/music/{name}.m3u", "ownerId": "id-admin", "public": True}
                        for n, name in enumerate(("Моя волна", "Волна по запросу", "Волна по запросу 2"))]
    people.hand_over()
    people.hand_over()
    assert [(row["id"], row["name"], row["public"]) for row in server.changed] == [("1", "Волна: Кино — Группа крови", True)]
    waves.begin("wave_request", "c", 2, artist("Алиса"))
    people.hand_over()
    assert server.changed[-1]["name"] == "Волна: Алиса"
    people.delete_imported("Волна по запросу.m3u")
    assert server.asked[-1] == ("admin", "DELETE", "playlist/1")


def test_waves_of_another_person_are_theirs(client, server):  # noqa: F811
    person_id = client.post("/api/people", json={"username": "masha", "password": "m"}).json["id"]
    with as_person(person_id):
        playlist_id, name = wave.playlist_of(artist("Кино"))
        assert (playlist_id, name) == (f"wave_request-{person_id}", "Волна по запросу (masha)")
        playlists.start_request(playlist_id, "m", 1, artist("Кино"))
        assert waves.latest().run == "m"
    assert waves.latest() is None and playlists.files_folder(f"wave_request4-{person_id}", "") == "Волна по запросу (masha)"
    client.delete(f"/api/people/{person_id}")
    with connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM waves").fetchone()[0] == 0
