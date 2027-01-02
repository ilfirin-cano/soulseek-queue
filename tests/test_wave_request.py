"""Волна по треку, исполнителю и избранному."""
import threading

import pytest

from soulqueue import navidrome, playlists, searches, wave, wave_sources as sources, waves
from soulqueue.db import connect, get_track
from test_wave import answers, ask, clean, finished, pause, song  # noqa: F401

TRACK = {"kind": "track", "artist": "Кино", "title": "Группа крови"}
ARTIST = {"kind": "artist", "artist": "Кино"}


@pytest.fixture
def world(monkeypatch):
    """У каждой песни свои похожие, у исполнителя — двадцать своих песен."""
    asked = []

    def similar(source, artist, title, pick):
        asked.append((source, artist, title))
        return [song(f"{artist}>{n}", "Песня", n) for n in range(10)]
    monkeypatch.setattr(sources, "similar", similar)
    monkeypatch.setattr(sources, "own_songs", lambda source, artist, count=50: [song(artist, f"Своя {n}", -n) for n in range(20)])
    return asked


def names(result):
    return [item["artist"] for item in result["items"]]


@pytest.mark.parametrize("source", ["yandex", "auto", "all"])
def test_track_wave_goes_from_the_track_to_its_neighbours(client, world, source):
    result = ask(client, about=TRACK, limit=20, source=source).get_json()
    found = names(result)
    assert len(found) == len(set(found)) == 20
    direct = [name for name in found if name.count(">") == 1]
    assert len(direct) == 10 and all(name.startswith("Кино>") for name in found)
    assert world[0][1:] == ("Кино", "Группа крови") and result["seeds"][0] == "Кино — Группа крови"
    assert result["playlist"]["playlist_id"] == "wave_request"


def test_track_itself_is_not_offered(client, answers):  # noqa: F811
    answers["yandex"] = [song("Кино", "Группа крови"), song("Алиса", "Мы вместе")]
    assert names(ask(client, about=TRACK).get_json()) == ["Алиса"]


@pytest.mark.parametrize("source", ["yandex", "all", "youtube"])
def test_artist_wave_mixes_own_songs(client, world, source):
    found = names(ask(client, about=ARTIST, limit=12, source=source).get_json())
    assert len(found) == 12 and [place for place, name in enumerate(found) if name == "Кино"] == [0, 4, 8]


def test_artist_wave_is_queued_with_own_songs(client, world):
    reply = client.post("/api/wave/start", json={"about": ARTIST, "limit": 12, "source": "yandex"}).json
    assert reply["playlist_id"] == "wave_request" and reply["playlist_name"] == "Волна по запросу"
    state = finished(client, reply["job"])
    assert names(state).count("Кино") == 3 and names(state)[0] == "Кино" and len(state["items"]) == 12
    assert state["items"][0]["source"].startswith("Песня исполнителя") and state["playlist_id"] == "wave_request"
    assert {row["playlist_id"] for row in client.get("/api/tracks").json} <= {"wave_request", None}
    assert client.get("/api/playlists/my_wave").status_code == 404


def test_own_songs_are_queued_even_without_similar(client, answers, monkeypatch):  # noqa: F811
    monkeypatch.setattr(sources, "own_songs", lambda *args: [song("Кино", f"Своя {n}") for n in range(20)])
    state = finished(client, client.post("/api/wave/start", json={"about": ARTIST, "limit": 8, "source": "yandex"}).json["job"])
    assert names(state) == ["Кино", "Кино"] and not state["error"]


def starred(monkeypatch, answer):
    monkeypatch.setattr(navidrome, "configured", lambda: True)
    monkeypatch.setattr(navidrome, "played_songs", lambda count: [])

    def call(method, **params):
        if method == "getAlbum":
            return {"album": {"song": [{"artist": "ДДТ", "title": "Осень"}]}}
        return {"starred2": answer}
    monkeypatch.setattr(navidrome, "navidrome_call", call)


def test_starred_wave_uses_songs_albums_and_artists(client, world, monkeypatch):
    starred(monkeypatch, {"song": [{"artist": "Кино", "title": "Пачка сигарет"}, {"artist": "Кино", "title": "Кукушка"}],
                          "album": [{"id": "a"}], "artist": [{"name": "Алиса"}]})
    result = ask(client, about={"kind": "starred"}, limit=12, source="yandex").get_json()
    assert set(result["seeds"]) == {"Кино — Пачка сигарет", "Кино — Кукушка", "ДДТ — Осень", "Алиса"} and len(result["items"]) == 12


def test_requests_that_cannot_work_are_explained(client, answers, monkeypatch):  # noqa: F811
    for about in ("x", {"kind": "x"}, {"kind": "artist"}, {"kind": "track", "artist": "Кино"}):
        assert ask(client, about=about).status_code == 400
        assert client.post("/api/wave/start", json={"about": about}).status_code == 400
    assert "Navidrome" in ask(client, about={"kind": "starred"}).json["error"]
    assert "написание" in ask(client, about=TRACK).json["error"]
    starred(monkeypatch, {})
    assert "ничего нет" in ask(client, about={"kind": "starred"}).json["error"]


def put(base, name):
    path = base / "playlists" / "Волна по запросу" / name
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(b"x")
    return f"Волна по запросу/{name}"


def test_wave_started_over_replaces_its_tracks(client, world, base):
    def start(artist):
        job = client.post("/api/wave/start", json={"about": {"kind": "artist", "artist": artist}, "limit": 4, "source": "yandex"}).json["job"]
        finished(client, job)
        with connect() as db:
            rows = db.execute("SELECT id FROM tracks ORDER BY rowid").fetchall()
        return [row["id"] for row in rows]
    first = start("Кино")
    assert len(first) == 4
    done, late = first[:2]
    with connect() as db:
        db.execute("UPDATE tracks SET status='downloaded' WHERE id=?", (done,))
        db.execute("UPDATE tracks SET status='downloading' WHERE id=?", (late,))
    playlists.append_navidrome_playlist_entry(get_track(done), put(base, "done.mp3"))
    m3u = base / "playlists" / "Волна по запросу.m3u"
    assert "done.mp3" in m3u.read_text(encoding="utf-8-sig")
    left = start("Кино")
    assert left[:2] == [done, late] and len(left) == 6  # Не начатые треки прежней волны ушли из очереди.
    playlists.append_navidrome_playlist_entry(get_track(late), put(base, "late.mp3"))
    playlists.append_navidrome_playlist_entry(get_track(left[2]), put(base, "new.mp3"))
    text = m3u.read_text(encoding="utf-8-sig")
    assert "new.mp3" in text and "done.mp3" not in text and "late.mp3" not in text
    assert (base / "playlists" / "Волна по запросу" / "done.mp3").exists()


def test_picked_by_hand_is_added_to_the_same_request(client, world):
    result = ask(client, about=ARTIST, limit=8, source="yandex", job="j1").get_json()

    def send(items, **extra):
        return client.post("/api/playlists", json={**result["playlist"], "items": items, "queue": True, **extra}).status_code
    assert send(result["items"][:2]) == send(result["items"][2:5]) == 201
    assert len(client.get("/api/tracks").json) == 5
    assert send(result["items"][5:], run="j2") == 201
    assert len(client.get("/api/tracks").json) == 3 and waves.latest().run == "j2"


def test_other_request_does_not_disturb_running_one(client, monkeypatch):
    gate = threading.Event()

    def similar(source, artist, title, pick):
        if artist == "Кино":
            assert gate.wait(5)
        return [song(f"{artist}>{n}", "Песня") for n in range(10)]
    monkeypatch.setattr(sources, "similar", similar)
    mine = {"kind": "track", "artist": "Алиса", "title": "Мы вместе"}
    old = client.post("/api/wave/start", json={"about": TRACK, "limit": 4, "source": "yandex"}).json
    assert client.post("/api/wave/start", json={"about": TRACK}).json["job"] == old["job"]  # Повтор не начинает второй подбор.
    new = client.post("/api/wave/start", json={"about": mine, "limit": 4, "source": "yandex"}).json
    assert new["started"] and new["job"] != old["job"]
    finished(client, new["job"])
    gate.set()
    finished(client, old["job"])
    rows = client.get("/api/tracks").json
    assert sorted(row["title"][:5] for row in rows) == ["Алиса"] * 4 + ["Кино>"] * 4
    assert wave.any_run() is None


def test_request_does_not_wait_for_my_wave(client, liked, monkeypatch):
    gate = threading.Event()

    def similar(source, artist, title, pick):
        assert artist.startswith("Кино") or gate.wait(5)
        return [song(f"{artist}>{n}", "Песня") for n in range(10)]
    monkeypatch.setattr(sources, "similar", similar)
    mine = client.post("/api/wave/start", json={"limit": 4, "source": "yandex"}).json
    other = client.post("/api/wave/start", json={"about": TRACK, "limit": 4, "source": "yandex"}).json
    assert other["started"] and len(finished(client, other["job"])["items"]) == 4
    assert wave.current_run() == mine["job"]
    gate.set()
    finished(client, mine["job"])


def test_request_is_searched_before_my_wave(client, add_track):
    for index in range(3):
        add_track(f"mine{index}", created=20, batch_id="m", playlist_id="my_wave")
        add_track(f"asked{index}", created=10, batch_id="r", playlist_id="wave_request")
    assert searches.claim_tracks() == ["asked0", "asked1", "asked2"]


def test_player_orders_wave_by_navidrome_song(client, world, monkeypatch):
    key = {"X-API-Key": client.post("/api/access-key").json["key"]}
    monkeypatch.setattr(navidrome, "navidrome_call", lambda method, **params: {"song": {"artist": "Кино", "title": "Группа крови"}})
    reply = client.post("/api/v1/wave", headers=key, json={"about": {"kind": "track", "navidrome_id": "7"}, "limit": 4, "source": "yandex"})
    assert reply.status_code == 202
    for _ in range(300):
        portion = client.get(f"/api/v1/wave/{reply.json['id']}", headers=key).json
        if not portion["picking"]:
            break
        pause()
    assert len(portion["items"]) == 4 and all(item["artist"].startswith("Кино>") for item in portion["items"])

    def refuse(method, **params):
        raise RuntimeError("Нет соединения с Navidrome")
    monkeypatch.setattr(navidrome, "navidrome_call", refuse)
    reply = client.post("/api/v1/wave", headers=key, json={"about": {"kind": "artist", "navidrome_id": "7"}})
    assert reply.status_code == 400 and "Нет соединения" in reply.json["error"]


def test_deezer_repeats_count_as_one_vote():
    found = {"deezer": [song("А", "Песня", 1)]}
    merged = wave.rank([(("Кино", str(n)), found) for n in range(5)], "mixed")
    assert next(iter(merged.values()))["score"] <= 1.2
