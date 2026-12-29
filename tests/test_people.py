import datetime
import sqlite3
import time

import pytest

from soulqueue import autofill, db, navidrome, people, playlists, portions, searches, singles, wave
from soulqueue.db import as_person, connect, get_track, save_settings, settings


@pytest.fixture(autouse=True)
def clean(client):
    wave.running.clear()
    autofill.listeners.clear()
    navidrome.sessions.clear()
    wave.navidrome_cache.clear()
    people.handover["error"] = None


@pytest.fixture
def server(monkeypatch):
    """Navidrome с администратором и двумя слушателями; помнит, кто что спрашивал."""
    class Server:
        users = {"admin": ("a", True), "masha": ("m", False), "petya": ("p", False)}
        playlists, changed, asked, songs = [], [], [], {}

    fake = Server()
    fake.playlists, fake.changed, fake.asked, fake.songs = [], [], [], {}

    def request(method, url, **kwargs):
        if url.endswith("/auth/login"):
            name, password = kwargs["json"]["username"].lower(), kwargs["json"]["password"]
            if fake.users.get(name, (None,))[0] != password:
                raise PermissionError
            return {"token": f"t-{name}", "id": f"id-{name}", "username": name, "isAdmin": fake.users[name][1]}
        who = kwargs["headers"]["X-ND-Authorization"].removeprefix("Bearer t-")
        fake.asked.append((who, method, url.split("/api/")[1]))
        if method == "PUT":
            fake.changed.append(kwargs["json"])
            next(item for item in fake.playlists if item["id"] == kwargs["json"]["id"]).update(kwargs["json"])
            return {}
        return fake.playlists if url.endswith("/playlist") else fake.songs.get(who, [])
    monkeypatch.setattr(navidrome, "_native_request", request)
    monkeypatch.setattr(navidrome, "navidrome_call", lambda *args, **kwargs: {})
    save_settings({"navidrome_url": "http://nd", "navidrome_username": "admin", "navidrome_password": "a"})
    return fake


@pytest.fixture
def masha(client, server):
    answer = client.post("/api/people", json={"username": "Masha", "password": "m"})
    assert answer.status_code == 201
    return answer.json


def put(base, playlist_id, name, count, person=""):
    """Положить в плейлист count готовых треков."""
    folder = base / "playlists" / name
    folder.mkdir(exist_ok=True)
    with connect() as conn:
        conn.execute("INSERT OR IGNORE INTO recommendation_playlists VALUES(?,?,'wave',1)", (playlist_id, name))
        for n in range(count):
            (folder / f"{n}.mp3").write_bytes(b"x")
            conn.execute("INSERT INTO playlist_entries(playlist_id,position,path,title,created) VALUES(?,?,?,?,1)",
                         (playlist_id, n + 1, f"{name}/{n}.mp3", f"Группа {n} - Песня {person}"))
    playlists.sync_navidrome_playlist()


def test_adding_needs_a_working_login_and_admin_rights(client, server):
    def add(username, password):
        return client.post("/api/people", json={"username": username, "password": password})
    assert "не принял" in add("masha", "не тот").json["error"] and "самого сервиса" in add("Admin", "a").json["error"]
    server.users = {**server.users, "admin": ("a", False)}
    assert "администратор" in add("masha", "m").json["error"]
    server.users = {**server.users, "admin": ("a", True)}
    first = add("masha", "m")
    server.users = {**server.users, "masha": ("новый", False)}
    again = add("MASHA", "новый")
    assert first.status_code == 201 and (again.status_code, again.json) == (200, {"id": first.json["id"], "key": None})
    listed = client.get("/api/people")
    assert [row["username"] for row in listed.json["people"]] == ["masha"] and "новый" not in listed.text
    with as_person(first.json["id"]):
        assert navidrome.connection() == ("http://nd", "masha", "новый")


def test_key_tells_whose_wave_it_is(client, server, masha, base):
    own = client.post("/api/access-key").json["key"]
    put(base, "my_wave", "Моя волна", 2)
    put(base, f"my_wave-{masha['id']}", "Моя волна (masha)", 3)
    with connect() as conn:
        for playlist_id, count, prefix in (("Моя волна", 2, "a"), ("Моя волна (masha)", 3, "m")):
            for n in range(count):
                conn.execute("INSERT INTO wave_portion_items(portion_id,artist,title,source,path,navidrome_id) VALUES('x','','','',?,?)",
                             (f"{playlist_id}/{n}.mp3", f"{prefix}{n}"))

    def tracks(key):
        return [track["navidrome_id"] for track in client.get("/api/v1/wave/mine", headers={"X-API-Key": key}).json["tracks"]]
    assert tracks(own) == ["a0", "a1"] and tracks(masha["key"]) == ["m0", "m1", "m2"] and tracks(own) == ["a0", "a1"]
    assert db.person.get() == ""   # Следующий запрос того же потока не должен стать чужим.
    client.delete("/api/v1/wave/mine/tracks/m1", headers={"X-API-Key": masha["key"]})
    assert tracks(masha["key"]) == ["m0", "m2"] and len(tracks(own)) == 2
    fresh = client.post(f"/api/people/{masha['id']}/key").json["key"]
    assert client.get("/api/v1/status", headers={"X-API-Key": masha["key"]}).status_code == 401
    assert client.get("/api/v1/status", headers={"X-API-Key": fresh}).status_code == 200


def test_key_of_a_person_works_without_the_owners_one(client, masha):
    assert client.get("/api/v1/status", headers={"X-API-Key": masha["key"]}).status_code == 200
    assert client.get("/api/v1/status", headers={"X-API-Key": "чужой".encode().hex()}).status_code == 401


def test_waves_of_two_people_run_side_by_side(client, server, masha, monkeypatch):
    seen = []

    def recommend(*args, job=None, send=None, about=None, **kwargs):
        seen.append((db.person.get(), navidrome.connection()[1]))
        send([{"artist": f"Группа {len(seen)}", "title": "Песня", "score": 1, "seeds": [], "sources": [], "url": "", "source": "deezer"}])
        return {"items": [1]}
    monkeypatch.setattr(wave, "recommend", recommend)
    monkeypatch.setattr(wave, "described", lambda item: item)
    client.post("/api/v1/wave", headers={"X-API-Key": masha["key"]}, json={})
    client.post("/api/wave/start", json={})
    client.post("/api/v1/wave", headers={"X-API-Key": masha["key"]}, json={"about": {"kind": "artist", "artist": "Ария"}})
    until = time.time() + 5
    while (wave.running or len(seen) < 3) and time.time() < until:
        time.sleep(.02)
    assert sorted(seen) == [("", "admin"), (masha["id"], "masha"), (masha["id"], "masha")]
    with connect() as conn:
        names = dict(conn.execute("SELECT id,name FROM recommendation_playlists").fetchall())
        queued = {row[0] for row in conn.execute("SELECT playlist_id FROM tracks")}
    assert names == {"my_wave": "Моя волна", f"my_wave-{masha['id']}": "Моя волна (masha)",
                     f"wave_request-{masha['id']}": "Волна по запросу (masha)"}
    assert queued == set(names)
    with as_person(masha["id"]):
        assert settings()["wave_request_run"] and playlists.request_wave()[1]["artist"] == "Ария"
    assert not settings()["wave_request_run"]


def test_plays_and_orders_are_separate(client, server, masha, base, monkeypatch):
    put(base, "my_wave", "Моя волна", 12)
    put(base, f"my_wave-{masha['id']}", "Моя волна (masha)", 12)
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    server.songs["masha"] = [{"id": str(n), "path": f"Моя волна (masha)/{n}.mp3", "playDate": now} for n in range(4)]
    orders = []
    monkeypatch.setattr(wave, "start", lambda *args, **kwargs: orders.append(db.person.get()) or ("порция", True))
    for person_id in people.everyone():
        with as_person(person_id):
            autofill.check()
    assert orders == [masha["id"]] and settings()["wave_autofill_portion"] == ""
    with as_person(masha["id"]):
        assert settings()["wave_autofill_portion"] == "порция" and autofill.stock(autofill.own().mine)[2] == 8
    assert autofill.stock(autofill.own().mine)[2] == 12


def test_what_was_shown_or_queued_for_one_is_new_for_another(client, server, masha, add_track):
    chosen = [("ария\0штиль", {"artist": "Ария", "title": "Штиль"})]
    wave.remember_shown(chosen)
    add_track("t1", title="Мастер - Воля", playlist_id=None, created=time.time())
    add_track("t2", title="Пилот - Небо", playlist_id=f"downloads-{masha['id']}", created=time.time())

    def held():
        return {title for _, title, _, _ in wave._events([])}, [row["title"] for row in wave._shown()]
    assert held() == ({"Воля"}, ["Штиль"])
    with as_person(masha["id"]):
        assert held() == ({"Небо"}, [])
        wave.remember_shown(chosen)
        wave.forget()
    assert held()[1] == ["Штиль"]


def test_downloads_go_to_the_one_who_asked(client, server, masha, base):
    answer = client.post("/api/v1/downloads", headers={"X-API-Key": masha["key"]}, json={"artist": "Ария", "title": "Штиль"})
    assert answer.json["started"] and singles.listing()["items"] == []
    with connect() as conn:
        track_id = conn.execute("SELECT id FROM tracks").fetchone()[0]
    assert searches.claim_tracks() == [track_id]
    (base / "downloads" / "Ария - Штиль.mp3").write_bytes(b"x")
    db.update_track(track_id, status="downloaded", username="u", filename="m\\Ария - Штиль.mp3", filesize=1)
    from soulqueue.files import move_completed_file
    assert move_completed_file(get_track(track_id)) == "Загрузки (masha)/Ария - Штиль.mp3"
    assert (base / "playlists" / "Загрузки (masha).m3u").exists() and not (base / "playlists" / "Загрузки.m3u").exists()
    # Своя загрузка той же песни идёт отдельно.
    singles.order("Ария", "Штиль")
    assert len(singles.listing()["items"]) == 1


def test_imported_playlists_are_handed_over_once(client, server, masha, base):
    put(base, "my_wave", "Моя волна", 1)
    put(base, f"my_wave-{masha['id']}", "Моя волна (masha)", 1)
    server.playlists = [
        {"id": "1", "name": "Моя волна", "path": "/music/Моя волна.m3u", "ownerId": "id-admin", "sync": True, "comment": "c"},
        {"id": "2", "name": "Моя волна (masha)", "path": "/music/Моя волна (masha).m3u", "ownerId": "id-admin", "sync": True, "comment": "c"},
        {"id": "3", "name": "Своё", "path": "", "ownerId": "id-admin", "sync": False}]
    people.hand_over()
    people.hand_over()
    assert [(row["id"], row["ownerId"], row["name"], row["sync"], row["comment"]) for row in server.changed] == [("2", "id-masha", "Моя волна", True, "c")]
    assert {who for who, _, _ in server.asked} == {"admin"} and people.handover["error"] is None


def test_removing_leaves_files_and_other_people_alone(client, server, masha, base, add_track):
    put(base, "my_wave", "Моя волна", 1)
    put(base, f"my_wave-{masha['id']}", "Моя волна (masha)", 1)
    add_track("t1", playlist_id="my_wave")
    add_track("t2", playlist_id=f"my_wave-{masha['id']}")
    wave.running[f"my_wave-{masha['id']}"] = {"key": "k", "about": None, "refill": False}
    with as_person(masha["id"]):
        save_settings({"wave_run": "k"})
    assert client.delete(f"/api/people/{masha['id']}").json == {"ok": True}
    assert client.delete(f"/api/people/{masha['id']}").status_code == 404
    assert client.get("/api/v1/status", headers={"X-API-Key": masha["key"]}).status_code == 401
    assert get_track("t1") and not get_track("t2") and not wave.running
    assert (base / "playlists" / "Моя волна (masha)" / "0.mp3").exists() and not (base / "playlists" / "Моя волна (masha).m3u").exists()
    assert (base / "playlists" / "Моя волна.m3u").exists()
    with connect() as conn:
        assert not conn.execute("SELECT 1 FROM settings WHERE key LIKE ?", (f"%-{masha['id']}",)).fetchone()


def test_wrong_password_is_shown_and_stops_nobody_else(client, server, masha, base):
    put(base, f"my_wave-{masha['id']}", "Моя волна (masha)", 1)
    server.users = {**server.users, "masha": ("другой", False)}
    navidrome.sessions.clear()
    with as_person(masha["id"]):
        autofill.check()
    assert "не принял" in client.get("/api/people").json["people"][0]["problem"]
    assert navidrome.last_played(1) == []


def test_old_shown_table_is_kept(client):
    with connect() as conn:
        conn.execute("DROP TABLE wave_shown")
        conn.execute("CREATE TABLE wave_shown (key TEXT PRIMARY KEY, shown REAL NOT NULL, artist TEXT, title TEXT)")
        conn.execute("INSERT INTO wave_shown VALUES('k',5,'Ария','Штиль')")
    db.init_db()
    db.init_db()
    assert [tuple(row) for row in wave._shown()] == [("k", "Ария", "Штиль", 5)]
    with connect() as conn, pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO wave_shown(key,shown) VALUES('k',6)")


def test_request_waves_of_everyone_survive_many_portions(client, server, masha, monkeypatch):
    monkeypatch.setattr(portions, "KEEP", 2)
    portions.begin("своя")
    save_settings({"wave_request_run": "своя"})
    with as_person(masha["id"]):
        portions.begin("машина")
        save_settings({"wave_request_run": "машина"})
    for n in range(5):
        portions.begin(f"п{n}")
    assert portions.payload("своя") and portions.payload("машина") and not portions.payload("п0")
